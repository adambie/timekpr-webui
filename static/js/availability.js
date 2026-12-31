function pollWhileVisible(callback, interval) {
    let timer;
    function update() {
        clearInterval(timer);
        if (document.visibilityState === 'visible') {
            callback();
            timer = setInterval(callback, interval);
        }
    }
    document.addEventListener('visibilitychange', update);
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', update, { once: true });
    } else {
        update();
    }
}

document.addEventListener('DOMContentLoaded', () => {
    const indicator = document.getElementById('task-status-indicator');
    const container = document.getElementById('task-status-container');
    const button = document.getElementById('check-now');

    async function check(force = false) {
        try {
            const response = await fetch('/api/check', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ force })
            });
            if (!response.ok) throw new Error('Availability check failed');
            const { status } = await response.json();
            if (status.last_error) throw new Error(status.last_error.message);
            if (container) container.style.display = 'none';
            if (indicator) {
                indicator.className = 'status-active';
                indicator.textContent = status.running ? 'Checking' : 'Ready';
                indicator.title = 'Automatic checks enabled while this page is visible';
            }
        } catch (error) {
            if (container) container.style.display = 'flex';
            if (indicator) {
                indicator.className = 'status-error';
                indicator.textContent = 'Error';
                indicator.title = error.message;
            }
        }
    }

    if (button) button.addEventListener('click', () => check(true));
    pollWhileVisible(check, 5000);
});
