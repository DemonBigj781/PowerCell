const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('dist/index.js', 'utf8');
const start = source.indexOf('const calibrationLabel =');
const end = source.indexOf('const PerformanceReadout =', start);
assert(start >= 0 && end > start);
const createElement = (type, props, text) => ({ type, props, text });
const { calibrationLabel, calibrationValue } = vm.runInNewContext(
    source.slice(start, end) + '\n({calibrationLabel, calibrationValue});',
    {window: {SP_REACT: {createElement}}});
assert.equal(calibrationLabel('Fan Power', true).props.style.color, '#72BDFF');
assert.equal(calibrationLabel('Fan Power', false), 'Fan Power');
assert.equal(calibrationValue(true, 40, false, 'Unavailable').text, '40%');
const failed = calibrationValue(false, null, true, 'Unavailable');
assert.equal(failed.text, 'Failed');
assert.equal(failed.props.style.color, '#FF8B8B');
assert.equal(calibrationValue(false, null, false, 'Unavailable'), 'Unavailable');
assert.equal(calibrationValue(false, null, true, '0.30 W (sensor)'), '0.30 W (sensor)');
console.log('7 calibration presentation tests passed');
