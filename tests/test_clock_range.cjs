const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('dist/index.js', 'utf8');
const start = source.indexOf('const clockMinimumForNewMaximum =');
const end = source.indexOf('const useSmt =', start);
assert(start >= 0 && end > start);

const dispatches = [];
const calls = [];
let cpuRange = { supported: true, min: 400, currentMin: 1500, currentMax: 3000 };
let gpuRange = { currentMin: 800, currentMax: 1600 };
const links = { cpu: { current: null }, gpu: { current: null } };
let component;
const react = {
    useState: () => [cpuRange, (x) => { cpuRange = x; }],
    useEffect: () => {},
    useRef: () => links[component],
    createElement: (type, props, ...children) => ({ type, props, children }),
};
const identity = (x) => x;
const [scale, renderCpu, renderGpu] = vm.runInNewContext(source.slice(start, end) +
    '\n[clockMinimumForNewMaximum, CpuClockControls, GpuRangeSliders];', {
    SP_REACT: react,
    window: { SP_REACT: react },
    DeckySection: 'section', DeckyRow: 'row', DeckySlider: 'slider',
    useSelector: (selector) => selector(),
    activeGameIdSelector: () => 'active',
    hardwareLockInfoSelector: () => ({ limits: { cpu: { detectedMaximum: 3500 } } }),
    getGpuFrequencyRangeSelector: () => ({ min: 200, max: 1600 }),
    getCurrentGpuFrequencySelector: () => gpuRange,
    useIsIntel: () => false,
    useDispatch: () => (x) => dispatches.push(x),
    setGpuFrequency: identity,
    updateTdpProfiles: identity,
    setCpuClockLimits: (x) => { calls.push(x); return Promise.resolve(); },
    t: (_, fallback) => fallback,
});
const plain = (x) => JSON.parse(JSON.stringify(x));
const cpu = () => { component = 'cpu'; return renderCpu(); };
const gpu = (props) => { component = 'gpu'; return renderGpu(props); };
const fresh = (min, max, next, floor) => scale({}, 'one', min, max, next, floor);
assert.equal(fresh(800, 1600, 800, 200), 400);
assert.equal(fresh(800, 1600, 300, 200), 200);
assert.equal(fresh(800, 1600, 1600, 200), 800);
assert.equal(fresh(800, 1600, 1800, 200), 900);
assert.equal(fresh(700, 1500, 800, 200), 373);
const link = {};
assert.equal(scale(link, 'one', 800, 1600, 200, 200), 200);
assert.equal(scale(link, 'one', 200, 200, 1600, 200), 800);
assert.equal(scale(link, 'two', 200, 200, 1600, 200), 1600);

const [cpuMin, cpuMax] = cpu().children.map((row) => row.children[0].props);
assert.equal(cpuMin.max, cpuMax.max);
assert.equal(cpuMin.min, cpuMax.min);
assert.equal(cpuMax.min, 400);
cpuMax.onChange(1000);
assert.deepEqual(plain(dispatches.pop()), { active: { minCpuFrequency: 500, maxCpuFrequency: 1000 } });
assert.deepEqual(plain(calls.pop()), { minMhz: 500, maxMhz: 1000, gameId: 'active' });
cpuMin.onChange(1000);
assert.deepEqual(plain(calls.pop()), { minMhz: 1000, maxMhz: 3000, gameId: 'active' });
cpuMax.onChange(1500);
const cpuMinAfter = cpu().children[0].children[0].props;
assert.equal(cpuMinAfter.value, 750);
assert.equal(cpuMinAfter.max, cpuMin.max);
cpuMinAfter.onChange(2500);
assert.deepEqual(plain(calls.pop()), { minMhz: 1500, maxMhz: 1500, gameId: 'active' });
cpu().children[1].children[0].props.onChange(2000);
assert.deepEqual(plain(calls.pop()), { minMhz: 2000, maxMhz: 2000, gameId: 'active' });

const [gpuMin, gpuMax] = gpu({ showSeparator: true }).children.map((slider) => slider.props);
assert.equal(gpuMin.max, gpuMax.max);
assert.equal(gpuMin.min, gpuMax.min);
assert.equal(gpuMax.min, 200);
gpuMax.onChange(800);
const lowered = plain(dispatches.pop());
assert.deepEqual(lowered, { min: 400, max: 800 });
gpuRange = { currentMin: lowered.min, currentMax: lowered.max };
const gpuMinAfter = gpu({ showSeparator: true }).children[0].props;
assert.equal(gpuMinAfter.value, 400);
assert.equal(gpuMinAfter.max, gpuMin.max);
gpu({ showSeparator: true }).children[1].props.onChange(200);
assert.deepEqual(plain(dispatches.pop()), { min: 200, max: 200 });
gpuRange = { currentMin: 200, currentMax: 200 };
gpu({ showSeparator: true }).children[1].props.onChange(1600);
assert.deepEqual(plain(dispatches.pop()), { min: 800, max: 1600 });
gpuRange = { currentMin: 400, currentMax: 800 };
gpuMinAfter.onChange(1000);
assert.deepEqual(plain(dispatches.pop()), { min: 800 });
gpuMin.onChange(600);
assert.deepEqual(plain(dispatches.pop()), { min: 600 });
console.log('CPU and GPU slider callbacks and proportional clock limits passed');
