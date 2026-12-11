// k6 flash-sale load test. Works against both the legacy Node API and the FastAPI version.
//   ./k6 run -e TARGET=fastapi -e BASE_URL=http://localhost:8000 bench/flash_sale.js
import http from 'k6/http';
import { check } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const TARGET = __ENV.TARGET || 'fastapi';
const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';
const PRODUCT_ID = Number(__ENV.PRODUCT_ID || 1);

const accepted = new Counter('orders_accepted');
const soldOut = new Counter('orders_sold_out');
const failed = new Counter('orders_failed');
const acceptedLatency = new Trend('latency_accepted', true);
const soldOutLatency = new Trend('latency_sold_out', true);

export const options = {
    vus: Number(__ENV.VUS || 500),
    duration: __ENV.DURATION || '10s',
    summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

const params = { headers: { 'Content-Type': 'application/json' }, timeout: '30s' };

export default function () {
    let res;
    if (TARGET === 'node') {
        res = http.post(`${BASE_URL}/buy/${PRODUCT_ID}`, '{}', params);
    } else {
        const body = JSON.stringify({ product_id: PRODUCT_ID, user_id: `vu${__VU}-${__ITER}` });
        res = http.post(`${BASE_URL}/api/orders`, body, params);
    }
    if (res.status === 202) { accepted.add(1); acceptedLatency.add(res.timings.duration); }
    else if (res.status === 400 || res.status === 409) { soldOut.add(1); soldOutLatency.add(res.timings.duration); }
    else failed.add(1);
    check(res, { 'accepted or sold out': (r) => [202, 400, 409].includes(r.status) });
}
