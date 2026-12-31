import threading
import time
import sqlite3
from datetime import datetime, date
import logging
import json
import traceback

from src.database import (
    db,
    ManagedUser,
    UserTimeUsage,
    Settings,
    UserWeeklySchedule,
    UserDailyTimeInterval,
    coerce_time_spent_day,
)
from src.ssh_helper import SSHClient

logger = logging.getLogger(__name__)

class BackgroundTaskManager:
    def __init__(self, app):
        self.app = app
        self.thread = None
        self.last_error = None
        self._task_lock = threading.Lock()
        self._next_check = 0

    def request_check(self, force=False):
        """Coalesce requests from visible tabs into one SSH pass every five seconds."""
        with self._task_lock:
            if self.thread and self.thread.is_alive():
                return
            if not force and time.monotonic() < self._next_check:
                return
            self.thread = threading.Thread(target=self._run_once, daemon=True)
            self.thread.start()
            self._next_check = time.monotonic() + 5

    def get_status(self):
        with self._task_lock:
            running = bool(self.thread and self.thread.is_alive())
            return {
                'running': running,
                'thread_alive': running,
                'last_error': self.last_error,
                'thread_id': self.thread.ident if running else None
            }

    def _run_once(self):
        try:
            with self.app.app_context():
                self._update_user_data()
            self.last_error = None
        except Exception as exc:
            logger.exception("User data update failed")
            self.last_error = {
                'message': str(exc),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            }

    def _update_user_data(self):
        """Update data for all valid users"""
        try:
            # Get all users with SQLAlchemy in a single query
            users = ManagedUser.query.all()
            logger.info("Found %d users in database", len(users))

            for user in users:
                try:
                    logger.info("Processing user: %s @ %s", user.username, user.system_ip)

                    # Connect to the system and get user info - use SSH key authentication
                    ssh_client = SSHClient(hostname=user.system_ip)

                    # Check if there's a pending time adjustment
                    if user.pending_time_adjustment is not None and user.pending_time_operation is not None:
                        logger.info(f"Attempting to apply pending time adjustment for {user.username}: {user.pending_time_operation}{user.pending_time_adjustment} seconds")

                        success, message = ssh_client.modify_time_left(
                            user.username,
                            user.pending_time_operation,
                            user.pending_time_adjustment
                        )

                        if success:
                            logger.info(f"Successfully applied pending time adjustment for {user.username}")
                            # Clear the pending adjustment immediately
                            user.pending_time_adjustment = None
                            user.pending_time_operation = None
                            db.session.commit()
                            logger.info("Cleared pending adjustment in database")
                        else:
                            logger.warning(f"Failed to apply pending time adjustment for {user.username}: {message}")
                    else:
                        logger.info(f"No pending time adjustment for {user.username}")

                    # Check if there's a pending weekly schedule sync
                    if user.weekly_schedule and not user.weekly_schedule.is_synced:
                        schedule_dict = user.weekly_schedule.get_schedule_dict()
                        logger.info(f"DEBUG - schedule_dict from database: {schedule_dict}")
                        _week_days = (
                            'monday', 'tuesday', 'wednesday', 'thursday',
                            'friday', 'saturday', 'sunday',
                        )
                        has_positive_limits = any(
                            (schedule_dict.get(d, 0) or 0) > 0 for d in _week_days
                        )
                        # set_weekly_time_limits rejects "all zero" — nothing to push; avoid endless WARNING loop
                        if not has_positive_limits:
                            logger.info(
                                "No daily limits > 0 in UI for %s; marking weekly schedule synced (remote unchanged)",
                                user.username,
                            )
                            user.weekly_schedule.mark_synced()
                            db.session.commit()
                        else:
                            logger.info(f"Attempting to sync weekly schedule for {user.username}")
                            success, message = ssh_client.set_weekly_time_limits(
                                user.username, schedule_dict
                            )
                            if success:
                                logger.info(f"Successfully synced weekly schedule for {user.username}")
                                user.weekly_schedule.mark_synced()
                                db.session.commit()
                                logger.info("Marked weekly schedule as synced in database")
                            else:
                                logger.warning(
                                    f"Failed to sync weekly schedule for {user.username}: {message}"
                                )
                    else:
                        if user.weekly_schedule:
                            logger.info(f"Weekly schedule already synced for {user.username}")
                        else:
                            logger.info(f"No weekly schedule configured for {user.username}")

                    # Check if there are pending time interval syncs
                    unsynced_intervals = UserDailyTimeInterval.query.filter_by(
                        user_id=user.id,
                        is_synced=False
                    ).all()

                    if unsynced_intervals:
                        logger.info(f"Attempting to sync {len(unsynced_intervals)} time intervals for {user.username}")

                        # Build intervals dict for SSH command (list per day)
                        intervals_dict = {}
                        for interval in user.time_intervals:
                            intervals_dict.setdefault(interval.day_of_week, []).append(interval)

                        success, message = ssh_client.set_allowed_hours(user.username, intervals_dict)

                        if success:
                            logger.info(f"Successfully synced time intervals for {user.username}")
                            # Mark all intervals as synced
                            for interval in unsynced_intervals:
                                interval.mark_synced()
                            db.session.commit()
                            logger.info("Marked time intervals as synced in database")
                        else:
                            logger.warning(f"Failed to sync time intervals for {user.username}: {message}")
                    else:
                        logger.info(f"No pending time interval syncs for {user.username}")

                    # Then update user info
                    logger.info("Validating user %s", user.username)
                    try:
                        is_valid, result_message, config_dict = ssh_client.validate_user(user.username)
                        logger.info("Validation result for %s: %s", user.username, is_valid)

                        if is_valid and config_dict:
                            # Update the last checked time
                            user.last_checked = datetime.utcnow()
                            user.last_config = json.dumps(config_dict)
                            user.is_valid = True  # Ensure is_valid is set to True

                            # Update or create today's usage data
                            today = date.today()
                            time_spent = coerce_time_spent_day(config_dict.get('TIME_SPENT_DAY', 0))

                            # Look for an existing record for today
                            usage = UserTimeUsage.query.filter_by(
                                user_id=user.id,
                                date=today
                            ).first()

                            if usage:
                                usage.time_spent = time_spent
                                logger.info(f"Updated existing usage record for {user.username}, time_spent={time_spent}")
                            else:
                                # Create a new record
                                usage = UserTimeUsage(
                                    user_id=user.id,
                                    date=today,
                                    time_spent=time_spent
                                )
                                db.session.add(usage)
                                logger.info(f"Created new usage record for {user.username}, time_spent={time_spent}")

                            # Make sure to commit after each user update
                            db.session.commit()
                            logger.info(f"Database committed for {user.username}")
                        else:
                            # Just update the last checked time
                            user.last_checked = datetime.utcnow()

                            # Don't change is_valid status for temporary failures
                            # This allows the user to stay visible on the dashboard
                            # Only set is_valid to False during the initial validation
                            if not user.is_valid and is_valid:
                                # If the user was previously invalid but is now valid, update status
                                user.is_valid = True

                            db.session.commit()
                            logger.warning(f"Failed to get data for {user.username}, keeping previous valid status")
                    except Exception as e:
                        # Connection error (e.g., PC is offline)
                        logger.error(f"Connection error for user {user.username}: {str(e)}")

                        # Update the last checked time but don't change validation status
                        user.last_checked = datetime.utcnow()
                        db.session.commit()
                        logger.info(f"Updated last_checked time for {user.username} but kept validation status")

                except Exception as e:
                    logger.error(f"Error updating user {user.username}: {str(e)}\n{traceback.format_exc()}")
                    # Continue with the next user, but make sure we commit any pending changes
                    db.session.rollback()

        except Exception as e:
            logger.error(f"Error in user data update: {str(e)}\n{traceback.format_exc()}")
            db.session.rollback()
            raise
