const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('dist/index.js', 'utf8');
const start = source.indexOf('const clockMinimumForNewMaximum =');
const end = source.indexOf('const useSmt =', start);
assert(start >= 0 && end > start);

const dispatches = [];
const calls = [];
const react = {
    useState: () => [{ supported: true, min: 400, currentMin: 1500, currentMax: 3000 }, () => {}],
    useEffect: () => {},
    createElement: (type, props, ...children) => ({ type, props, children }),
};
const identity = (x) => x;
const [scale, cpu, gpu] = vm.runInNewContext(source.slice(start, end) +
    '\n[clockMinimumForNewMaximum, CpuClockControls, GpuRangeSliders];', {
    SP_REACT: react,
    window: { SP_REACT: react },
    DeckySection: 'section', DeckyRow: 'row', DeckySlider: 'slider',
    useSelector: (selector) => selector(),
    activeGameIdSelector: () => 'active',
    hardwareLockInfoSelector: () => ({ limits: { cpu: { detectedMaximum: 3500 } } }),
    getGpuFrequencyRangeSelector: () => ({ min: 200, max: 1600 }),
    getCurrentGpuFrequencySelector: () => ({ currentMin: 800, currentMax: 1600 }),
    useIsIntel: () => false,
    useDispatch: () => (x) => dispatches.push(x),
    setGpuFrequency: identity,
    updateTdpProfiles: identity,
    setCpuClockLimits: (x) => { calls.push(x); return Promise.resolve(); },
    t: (_, fallback) => fallback,
});
const plain = (x) => JSON.parse(JSON.stringify(x));
assert.equal(scale(800, 1600, 800, 200), 400);
assert.equal(scale(800, 1600, 300, 200), 200);
assert.equal(scale(800, 1600, 1600, 200), 800);
assert.equal(scale(800, 1600, 1800, 200), 800);
assert.equal(scale(700, 1500, 800, 200), 373);

const [cpuMin, cpuMax] = cpu().children.map((row) => row.children[0].props);
assert.equal(cpuMin.max, 3000);
assert.equal(cpuMax.min, 400);
cpuMax.onChange(1000);
assert.deepEqual(plain(dispatches.pop()), { active: { minCpuFrequency: 500, maxCpuFrequency: 1000 } });
assert.deepEqual(plain(calls.pop()), { minMhz: 500, maxMhz: 1000, gameId: 'active' });
cpuMin.onChange(1000);
assert.deepEqual(plain(calls.pop()), { minMhz: 1000, maxMhz: 3000, gameId: 'active' });

const [gpuMin, gpuMax] = gpu({ showSeparator: true }).children.map((slider) => slider.props);
assert.equal(gpuMin.max, 1600);
assert.equal(gpuMax.min, 200);
gpuMax.onChange(800);
assert.deepEqual(plain(dispatches.pop()), { min: 400, max: 800 });
gpuMin.onChange(600);
assert.deepEqual(plain(dispatches.pop()), { min: 600 });
console.log('CPU and GPU slider callbacks and proportional clock limits passed');
