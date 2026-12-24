const assert = require('node:assert/strict');
const { readFileSync, readdirSync } = require('node:fs');
const { spawnSync } = require('node:child_process');
const { test } = require('node:test');
function readScript(file) {
  const dir = `.github/scripts/${file.slice(0, -3)}`;
  let text = readFileSync(`.github/scripts/${file}`, 'utf8');
  try { for (const m of readdirSync(dir).sort()) text += readFileSync(`${dir}/${m}`, 'utf8'); } catch {}
  return text;
}

const files = ['free-model-factory-worker-primitives.sh', 'free-model-factory-worker.sh',
  'nvidia-factory-worker.sh', 'omniroute-factory-worker.sh', 'factory-fork-execute.sh'];
function render(file, suffix, stage = 'factory:changes-requested', ciEvidence) {
  const source = readScript(file);
  const assignment = source.match(/^\s*prompt=".*"$/m)[0];
  const vars = ['WORKER', 'WORKER_ID', 'SOURCE', 'MODEL', 'RUNTIME_MODEL', 'target', 'mission',
    'REQUESTED_PR', 'EXPECTED_HEAD', 'RUNNER_TEMP', 'PROVIDER', 'CALL_SIGN'];
  const result = spawnSync('bash', ['-c',
    `source .github/scripts/factory-review-mission.sh\n${assignment}\nprintf '%s' "$prompt"`], {
    encoding: 'utf8',
    env: { ...Object.fromEntries(vars.map(key => [key, `${key}-${suffix}`])),
      ASSIGNED_PR_STAGE: stage, ...(ciEvidence && { FACTORY_CI_REPAIR_MISSION: ciEvidence }) },
  });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout;
}
for (const file of files) {
  test(`${file}: changing run identity cannot break the stable policy prefix`, () => {
    const first = render(file, 'first');
    const second = render(file, 'second');
    const boundary = first.indexOf(' Run context:');
    assert.ok(boundary > (file.startsWith('factory-fork') ? 300 : 400), `stable prefix too short: ${boundary}`);
    assert.equal(first.slice(0, boundary), second.slice(0, boundary));
    assert.notEqual(first.slice(boundary), second.slice(boundary));
    assert.match(first.slice(0, boundary), /Do not commit or push|do not post comments, commit, push/);
    assert.match(first.slice(0, boundary), /focused validation|run tests/);
    if (!file.startsWith('factory-fork')) {
      assert.match(first.slice(0, boundary), /AGENTS\.md/);
      assert.match(first.slice(0, boundary), /alter automation schedules/);
      assert.ok(first.endsWith('mission-first'));
    }
  });
}
for (const file of files.filter(name => !name.startsWith('factory-fork'))) {
  test(`${file}: the review lane asks for an independent read-only review`, () => {
    const first = render(file, 'first', 'factory:review');
    const boundary = first.indexOf(' Run context:');
    const prefix = first.slice(0, boundary);
    assert.match(prefix, /independent source-only review lane: it is read-only/i);
    assert.match(prefix, /controller verified all required CI passed before assigning this review/i);
    assert.match(prefix, /Do not edit repository files, run or rerun builds, tests or CI/);
    assert.doesNotMatch(prefix, /Edit only the assigned target, run focused validation/);
  });
}

for (const file of files.filter(name => name.startsWith('free-model-'))) {
  test(`${file}: CI evidence is appended without changing the shared policy prefix`, () => {
    const plain = render(file, 'ci', 'factory:ci');
    const evidence = 'CI REPAIR EVIDENCE for the assigned SHA';
    const enriched = render(file, 'ci', 'factory:ci', evidence);
    assert.ok(plain.endsWith('mission-ci'));
    assert.equal(enriched, `${plain} ${evidence}`);
  });
}
