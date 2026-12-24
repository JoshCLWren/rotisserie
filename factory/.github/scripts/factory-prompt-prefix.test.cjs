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
// Brief wording is not the contract; the instructions are. Assert meaning
// markers (who, what is forbidden, what evidence is trusted) so a rename or
// rephrase does not break these tests. Exact text stays only for structure
// the wrapper parses, such as the " Run context:" boundary.
const CONCEPTS = {
  noCommitOrPush: /do not[^.]{0,60}\b(commit|push)\b/i,
  validation: /\b(focused validation|run (the )?tests|validate)\b/i,
  agentsDoc: /AGENTS\.md/,
  noScheduleChange: /(do not|never)[^.]{0,90}\b(alter|change|modify)\b[^.]{0,30}schedules?/i,
  independentReview: /independent[^.]{0,40}\breview\b/i,
  readOnly: /\b(read-only|source-only)\b/i,
  trustedGreenCi: /(controller|coordinator)[^.]{0,60}\b(verified|confirmed)\b[^.]{0,60}\bCI\b[^.]{0,30}\bpass/i,
  noEdit: /do not[^.]{0,40}\bedit\b/i,
  noRunTestsOrCi: /do not[^.]{0,80}\b(run|rerun)\b[^.]{0,40}\b(tests?|CI|builds?)\b/i,
  editLaneInstruction: /\bedit only\b[^.]{0,60}\bvalidation\b/i,
};
function assertConcept(text, name) {
  assert.match(text, CONCEPTS[name], `missing brief concept: ${name}`);
}
for (const file of files) {
  test(`${file}: changing run identity cannot break the stable policy prefix`, () => {
    const first = render(file, 'first');
    const second = render(file, 'second');
    const boundary = first.indexOf(' Run context:');
    assert.ok(boundary > (file.startsWith('factory-fork') ? 300 : 400), `stable prefix too short: ${boundary}`);
    assert.equal(first.slice(0, boundary), second.slice(0, boundary));
    assert.notEqual(first.slice(boundary), second.slice(boundary));
    assertConcept(first.slice(0, boundary), 'noCommitOrPush');
    assertConcept(first.slice(0, boundary), 'validation');
    if (!file.startsWith('factory-fork')) {
      assertConcept(first.slice(0, boundary), 'agentsDoc');
      assertConcept(first.slice(0, boundary), 'noScheduleChange');
      assert.ok(first.endsWith('mission-first'));
    }
  });
}
for (const file of files.filter(name => !name.startsWith('factory-fork'))) {
  test(`${file}: the review lane asks for an independent read-only review`, () => {
    const first = render(file, 'first', 'factory:review');
    const boundary = first.indexOf(' Run context:');
    const prefix = first.slice(0, boundary);
    assertConcept(prefix, 'independentReview');
    assertConcept(prefix, 'readOnly');
    assertConcept(prefix, 'trustedGreenCi');
    assertConcept(prefix, 'noEdit');
    assertConcept(prefix, 'noRunTestsOrCi');
    assert.doesNotMatch(prefix, CONCEPTS.editLaneInstruction);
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
