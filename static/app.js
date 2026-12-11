// Same-origin when served by the API itself; the Vercel-hosted copy talks to Render.
const API_BASE_URL = location.hostname.endsWith('.vercel.app') ? 'https://inv-eng.onrender.com' : '';
const PRODUCT_ID = 1;
const stockDisplay = document.getElementById('stockDisplay');
const buyBtn = document.getElementById('buyBtn');
const simulateBtn = document.getElementById('simulateBtn');
const logsContainer = document.getElementById('logs');
const connStatus = document.getElementById('connStatus');
const explanationPanel = document.getElementById('explanationPanel');
const explanationText = document.getElementById('explanationText');

let currentStock = null;
let pollingInterval = null;

// Helper: Format integers
const formatNum = (num) => new Intl.NumberFormat().format(num);

function logDetail(msg, type = 'info') {
    const el = document.createElement('div');
    el.className = `log-entry log-${type}`;

    // Add timestamp
    const time = new Date().toISOString().split('T')[1].substring(0, 12);
    el.innerHTML = `<span class="highlight">[${time}]</span> ${msg}`;

    logsContainer.appendChild(el);
    logsContainer.scrollTop = logsContainer.scrollHeight;

    if (logsContainer.children.length > 50) {
        logsContainer.removeChild(logsContainer.firstChild);
    }
}

function updateConnectionStatus(isOnline) {
    if (isOnline) {
        connStatus.textContent = '● Services Online';
        connStatus.className = 'status-badge online';
    } else {
        connStatus.textContent = '● Redis Offline';
        connStatus.className = 'status-badge offline';
    }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function placeOrder(userId, timeoutMs) {
    return fetch(`${API_BASE_URL}/api/orders`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() },
        body: JSON.stringify({ product_id: PRODUCT_ID, quantity: 1, user_id: userId }),
        signal: AbortSignal.timeout(timeoutMs),
    });
}

// Wait until the worker has written every accepted order to PostgreSQL.
async function waitForSettlement(since, expected, timeoutMs = 30000) {
    const deadline = Date.now() + timeoutMs;
    let stats = null;
    while (Date.now() < deadline) {
        const res = await fetch(`${API_BASE_URL}/api/products/${PRODUCT_ID}/stats?since=${encodeURIComponent(since)}`);
        stats = await res.json();
        if (stats.confirmed_orders + stats.rejected_orders >= expected) return stats;
        await sleep(300);
    }
    return stats;
}

function showExplanation(successes, soldOuts, errors, duration, initialStock, requestedBuyers, dbStats) {
    explanationPanel.classList.remove('hidden');

    // Non-technical explanation generation
    let text = `You just had <strong>${formatNum(requestedBuyers)}</strong> people try to buy your sneaker in exactly <strong>${duration} milliseconds</strong>! `;

    if (successes > 0 && successes <= initialStock) {
        text += `Because you only had <strong>${formatNum(initialStock)}</strong> in stock, the system perfectly accepted <strong>${formatNum(successes)}</strong> orders. `;
    } else if (successes === 0 && soldOuts > 0) {
        text += `The item was completely <strong>sold out</strong>, so the system instantly rejected all <strong>${formatNum(soldOuts)}</strong> attempts using the Redis Cache without crashing. `;
    }

    if (soldOuts > 0 && successes > 0) {
        text += `The other <strong>${formatNum(soldOuts)}</strong> customers were gracefully turned away with a "Sold Out" message. `;
    }

    if (errors > 0) {
        text += `(Note: There were ${errors} unexpected errors, usually meaning the server was turned off or overloaded). `;
    }

    // The punchline: judged on what PostgreSQL actually recorded, not on HTTP responses.
    const confirmed = dbStats ? dbStats.confirmed_units : successes;
    if (dbStats) {
        text += `<br><br><strong>Database check:</strong> <strong>${formatNum(confirmed)}</strong> orders confirmed in PostgreSQL, remaining stock <strong>${formatNum(dbStats.stock_db)}</strong>.`;
    }
    const oversold = confirmed > initialStock;
    if (oversold) {
        text += `<br><br><strong style="color:var(--danger)">SYSTEM FAILURE:</strong> We oversold by ${successes - initialStock} items! The concurrency lock failed.`;
    } else {
        text += `<br><br><strong style="color:var(--success)">MISSION ACCOMPLISHED:</strong> Notice how the system didn't sell a single unit more than what was available? By using <span class="highlight">Redis</span> and <span class="highlight">Pessimistic Locking</span>, we completely prevented the "Overselling" problem that ruins flash sales!`;
    }

    explanationText.innerHTML = text;
}

async function fetchStock() {
    try {
        const res = await fetch(`${API_BASE_URL}/api/stock/${PRODUCT_ID}`, { signal: AbortSignal.timeout(3000) });
        if (!res.ok) throw new Error('Network error');
        const data = await res.json();

        updateConnectionStatus(true);

        if (currentStock !== data.stock) {
            currentStock = data.stock;
            stockDisplay.textContent = formatNum(currentStock);

            // Pop animation on change
            stockDisplay.classList.remove('pop');
            void stockDisplay.offsetWidth; // trigger reflow
            stockDisplay.classList.add('pop');

            if (currentStock <= 0) {
                stockDisplay.classList.add('out-of-stock');
                buyBtn.querySelector('.btn-text').textContent = 'Sold Out';
                buyBtn.disabled = true;
            } else {
                stockDisplay.classList.remove('out-of-stock');
                buyBtn.querySelector('.btn-text').textContent = 'Buy Now';
                buyBtn.disabled = false;
            }
            simulateBtn.disabled = false;
        }
    } catch (err) {
        updateConnectionStatus(false);
    }
}

async function buyProduct() {
    buyBtn.disabled = true;
    buyBtn.querySelector('.btn-text').textContent = 'Securing...';

    try {
        const startTime = performance.now();
        const res = await placeOrder(`web-${crypto.randomUUID().slice(0, 8)}`, 5000);
        const data = await res.json();
        const latency = Math.round(performance.now() - startTime);

        if (res.status === 202) {
            logDetail(`Order accepted (${latency}ms). Waiting for confirmation...`, 'success');
            trackOrder(data.order_id);
        } else {
            logDetail(`Rejected: ${data.message || data.code} (${latency}ms)`, 'error');
        }
    } catch (err) {
        logDetail(`Error: ${err.message}`, 'error');
    } finally {
        await fetchStock();
    }
}

async function trackOrder(orderId) {
    for (let i = 0; i < 20; i++) {
        await sleep(250);
        const res = await fetch(`${API_BASE_URL}/api/orders/${orderId}`);
        if (!res.ok) continue;
        const order = await res.json();
        if (order.status === 'CONFIRMED') return logDetail(`Order ${orderId.slice(0, 8)} CONFIRMED in database`, 'success');
        if (order.status === 'REJECTED') return logDetail(`Order ${orderId.slice(0, 8)} REJECTED (${order.reason})`, 'error');
    }
    logDetail(`Order ${orderId.slice(0, 8)} still processing...`, 'info');
}

async function simulateTraffic() {
    const numRequests = parseInt(document.getElementById('simBuyers').value) || 100;
    const initialStock = parseInt(document.getElementById('setupStock').value) || 70;

    simulateBtn.disabled = true;
    buyBtn.disabled = true;
    explanationPanel.classList.add('hidden'); // hide while running

    // 1. Set the initial stock 
    logDetail(`Initializing database and cache stock to ${initialStock}...`, 'info');
    let saleStartedAt;
    try {
        const setup = await fetch(`${API_BASE_URL}/api/stock/${PRODUCT_ID}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ stock: initialStock })
        });
        if (!setup.ok) throw new Error(`HTTP ${setup.status}`);
        saleStartedAt = (await setup.json()).sale_started_at;
        await fetchStock(); // Refresh UI instantly
    } catch (err) {
        logDetail(`Failed to setup backend stock: ${err.message}`, 'error');
        simulateBtn.disabled = false;
        buyBtn.disabled = false;
        return;
    }

    logDetail(`Bombarding server with ${numRequests} concurrent virtual buyers...`, 'warning');

    // Stop polling during heavy load to dedicate browser network to POST
    clearInterval(pollingInterval);

    const startTime = performance.now();
    const promises = [];

    for (let i = 0; i < numRequests; i++) {
        promises.push(
            placeOrder(`sim-${i}`, 10000)
                .then(async r => {
                    const text = await r.text();
                    try {
                        return { status: r.status, data: JSON.parse(text) };
                    } catch {
                        return { status: r.status, data: { message: text } };
                    }
                })
                .catch(e => ({ status: 0, error: e.message }))
        );
    }

    // Fire all requests concurrently
    const results = await Promise.allSettled(promises);
    const endTime = performance.now();

    let successes = 0;
    let outOfStocks = 0;
    let errors = 0;

    results.forEach(res => {
        if (res.status === 'fulfilled') {
            const { status, data } = res.value;
            if (status === 202 || status === 200) successes++;
            else if (status === 409) outOfStocks++;
            else errors++;
        } else {
            errors++;
        }
    });

    const duration = Math.round(endTime - startTime);
    logDetail(`Simulation finished in ${duration}ms!`, 'info');
    logDetail(`Captured: ${successes} Success, ${outOfStocks} Sold Out, ${errors} Errors`, 'success');

    logDetail(`Waiting for the worker to settle ${successes} orders in PostgreSQL...`, 'info');
    const dbStats = await waitForSettlement(saleStartedAt, successes);
    if (dbStats) {
        logDetail(`Database: ${dbStats.confirmed_units} confirmed, stock ${dbStats.stock_db}`, 'success');
    }

    // Show non-tech explanation
    showExplanation(successes, outOfStocks, errors, duration, initialStock, numRequests, dbStats);

    // Restart polling
    pollingInterval = setInterval(fetchStock, 1000);
    await fetchStock();
    simulateBtn.disabled = false;
}

buyBtn.addEventListener('click', buyProduct);
simulateBtn.addEventListener('click', simulateTraffic);

document.getElementById('simBuyers').addEventListener('input', (e) => {
    simulateBtn.textContent = `Setup & Simulate ${e.target.value} Buyers`;
});

// Initial start
fetchStock().then(() => {
    pollingInterval = setInterval(fetchStock, 1000);
});
