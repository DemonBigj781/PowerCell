const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('dist/index.js', 'utf8');
const start = source.indexOf('const clockMinimumForNewMaximum =');
const end = source.indexOf('const useSmt =', start);
assert(start >= 0 && end > start);

const dispatches = [];
const cpuRange = { supported: true, min: 400, currentMin: 1500, currentMax: 3000 };
const state = { settings: { tdpProfiles: { active: {} } } };
let gpuRange = { currentMin: 800, currentMax: 1600 };
const links = { cpu: { current: null }, gpu: { current: null } };
let component;
const react = {
    useState: () => [cpuRange, () => {}],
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
    useSelector: (selector) => selector(state),
    activeGameIdSelector: () => 'active',
    hardwareLockInfoSelector: () => ({ limits: { cpu: { detectedMaximum: 3500 } } }),
    getGpuFrequencyRangeSelector: () => ({ min: 200, max: 1600 }),
    getCurrentGpuFrequencySelector: () => gpuRange,
    useIsIntel: () => false,
    useDispatch: () => (x) => {
        dispatches.push(x);
        if (x.gameId) state.settings.tdpProfiles[x.gameId] = {
            minCpuFrequency: x.min, maxCpuFrequency: x.max,
        };
    },
    setGpuFrequency: identity,
    setCpuClockRange: identity,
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
assert.deepEqual(plain(dispatches.pop()), { min: 500, max: 1000, gameId: 'active' });
const cpuSlider = (index) => cpu().children[index].children[0].props;
assert.equal(cpuSlider(0).value, 500);
assert.equal(cpuSlider(1).value, 1000);
cpuSlider(1).onChange(400);
assert.deepEqual(plain(dispatches.pop()), { min: 400, max: 400, gameId: 'active' });
cpuSlider(1).onChange(3000);
assert.deepEqual(plain(dispatches.pop()), { min: 1500, max: 3000, gameId: 'active' });
cpuSlider(0).onChange(1000);
assert.deepEqual(plain(dispatches.pop()), { min: 1000, max: 3000, gameId: 'active' });
cpuSlider(1).onChange(1500);
assert.deepEqual(plain(dispatches.pop()), { min: 500, max: 1500, gameId: 'active' });
assert.equal(cpuSlider(0).max, cpuMin.max);
cpuSlider(0).onChange(2500);
assert.deepEqual(plain(dispatches.pop()), { min: 1500, max: 1500, gameId: 'active' });
cpuSlider(1).onChange(2000);
assert.deepEqual(plain(dispatches.pop()), { min: 2000, max: 2000, gameId: 'active' });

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

const reducerStart = source.indexOf('        setCpuClockRange: (state, action) => {');
const reducerEnd = source.indexOf('        setGpuFrequency:', reducerStart);
const middlewareStart = source.indexOf('const resetTdpActionTypes =');
const middlewareEnd = source.indexOf('const commonMiddleware =', middlewareStart);
assert(reducerStart >= 0 && reducerEnd > reducerStart);
assert(middlewareStart >= 0 && middlewareEnd > middlewareStart);
const scheduled = new Map();
const saves = [];
const fakeLodash = {
    merge: (into, patch) => {
        for (const [key, value] of Object.entries(patch))
            into[key] = { ...into[key], ...value };
    },
    debounce: (fn, delay) => (...args) => {
        assert.equal(delay, 1000);
        scheduled.set(fn, () => fn(...args));
    },
};
const symbols = [
    'setEnableTdpProfiles', 'updateTdpProfiles', 'setCurrentGameInfo', 'resumeAction',
    'setGpuMode', 'setGpuFrequency', 'setCpuClockRange', 'setFixedGpuFrequency',
    'setReduxTdp', 'updatePollRate', 'updateAdvancedOption', 'cleanupAction',
];
const [reducer, middleware] = vm.runInNewContext(
    'const reducer = ({' + source.slice(reducerStart, reducerEnd) + '}).setCpuClockRange;\n' +
    source.slice(middlewareStart, middlewareEnd) + '\n[reducer, settingsMiddleware];',
    {
        ...Object.fromEntries(symbols.map((type) => [type, { type }])),
        lodashExports: fakeLodash,
        getAdvancedOptionsInfoSelector: () => ({ advancedState: {} }),
        activeGameIdSelector: () => 'active',
        saveTdpProfiles: (x) => saves.push(plain(x)),
        persistTdp: () => {},
    },
);
const store = { settings: { tdpProfiles: { active: { minGpuFrequency: 300 } } } };
const dispatchClock = middleware({ getState: () => store })((action) => reducer(store.settings, action));
dispatchClock({ type: 'setCpuClockRange', payload: { gameId: 'active', min: 500, max: 1000 } });
assert.equal(store.settings.tdpProfiles.active.minCpuFrequency, 500);
dispatchClock({ type: 'setCpuClockRange', payload: { gameId: 'active', min: 700, max: 1400 } });
assert.equal(saves.length, 0);
assert.equal(scheduled.size, 1);
for (const flush of scheduled.values()) flush();
assert.deepEqual(saves, [{ tdpProfiles: { active: {
    minGpuFrequency: 300, minCpuFrequency: 700, maxCpuFrequency: 1400,
} }, currentGameId: 'active', advanced: {} }]);
console.log('CPU range updates save only the final pair without changing GPU settings');
