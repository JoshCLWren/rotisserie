// Issue #166 regressions: prose, fenced, malformed, and prefix markers must
// not mutate factory labels; only complete well-formed marker lines outside
// fenced blocks count. Handler-level cases reuse the minimal doubles modeled
// on factory-visibility.test.cjs.
const assert = require('node:assert/strict');
const test = require('node:test');
process.env.GITHUB_REPOSITORY = 'acme/widgets';
const reconcile = require('./factory-visibility.cjs');
const markers = require('./factory-visibility-markers.cjs');

const HEAD = 'a'.repeat(40);

function contextFor(eventName, payload) {
  return { eventName, payload, repo: { owner: 'acme', repo: 'widgets' } };
}

function githubFor({ labels = [], setLabels } = {}) {
  const definitions = [
    'factory', 'factory:local', 'factory:unowned', 'factory:building', 'factory:review',
    'factory:changes-requested', 'factory:ci', 'factory:ready', 'factory:blocked', 'factory:approved',
  ].map(name => ({ name, color: '0366D6', description: `Factory label ${name}` }));
  const api = {
    listLabelsForRepo: async () => ({ data: definitions, headers: {}, status: 200 }),
    listLabelsOnIssue: async () => ({ data: labels.map(name => ({ name })), headers: {}, status: 200 }),
    listComments: async () => ({ data: [], headers: {}, status: 200 }),
    createLabel: async () => ({ data: {}, headers: {}, status: 201 }),
    updateLabel: async () => ({ data: {}, headers: {}, status: 200 }),
    setLabels: async params => {
      if (setLabels) setLabels(params);
      return { data: {}, headers: {}, status: 200 };
    },
  };
  return {
    graphql: async () => ({
      repository: { pullRequest: { reviewThreads: { nodes: [], pageInfo: { hasNextPage: false, endCursor: null } } } },
    }),
    rest: {
      issues: api,
      pulls: {
        listReviews: async () => ({ data: [], headers: {}, status: 200 }),
        get: async ({ pull_number }) => ({
          data: {
            number: pull_number, state: 'open', body: '',
            head: { sha: HEAD, ref: 'factory/1-1-x', repo: { full_name: 'acme/widgets' } },
          },
        }),
      },
      checks: { listForRef: async () => ({ data: { check_runs: [] } }) },
    },
  };
}

function issueComment({ body, association = 'OWNER', login = 'JoshCLWren', number = 44, isPr = true }) {
  return contextFor('issue_comment', {
    issue: { number, ...(isPr ? { pull_request: { url: `https://api.github.test/pulls/${number}` } } : {}) },
    comment: { author_association: association, user: { login }, body },
  });
}

test('stageFrom accepts only complete marker lines with full field sets', () => {
  // Positive controls: canonical whole-line markers keep their stages.
  assert.equal(markers.stageFrom('widgets', `<!-- widgets-factory-ready-v2:${HEAD} -->`), 'factory:ready');
  assert.equal(markers.stageFrom('widgets', `<!-- widgets-factory-review-v2:${HEAD}:pass -->`), 'factory:ci');
  assert.equal(markers.stageFrom('widgets', `<!-- widgets-factory-review-v2:${HEAD}:changes-required -->`), 'factory:changes-requested');
  assert.equal(markers.stageFrom('widgets', '<!-- widgets-factory-needs-human-v1:issue-5 -->'), 'factory:blocked');
  assert.equal(markers.stageFrom('widgets', '<!-- widgets-factory-review-claim-v3:pr-44:some-worker:123 -->'), 'factory:review');
  assert.equal(markers.stageFrom('widgets', '<!-- widgets-factory-implement-claim-v3:issue-44:local:123:attempt-1 -->'), 'factory:building');
  assert.equal(markers.stageFrom('widgets', `<!-- widgets-factory-fix-progress-v3:${HEAD}:local:123 -->`), 'factory:building');

  // Prose, fenced, prefix-only, wrong-arity, and malformed markers: no stage.
  for (const body of [
    `Review policy docs: an owner writes this.\nExample format: widgets-factory-ready-v2:${HEAD}`,
    `Example: <!-- widgets-factory-ready-v2:${HEAD} -->`,
    '```\n<!-- widgets-factory-ready-v2:' + HEAD + ' -->\n```',
    '<!-- widgets-factory-ready-v2:SHA:changes-required -->',
    '<!-- widgets-factory-review-v2:SHA:changes-required -->',
    '<!-- widgets-factory-review-v2:abc:pass -->',
    '<!-- widgets-factory-ready-v2: -->',
    `widgets-factory-ready-v2:${HEAD}`,
    `<!-- widgets-factory-ready-v2:${HEAD}:extra -->`,
  ]) {
    assert.equal(markers.stageFrom('widgets', body), null, body);
  }
});

test('workerFrom and releasedIn ignore prose and fenced markers', () => {
  const claim = '<!-- widgets-factory-implement-claim-v3:issue-44:local:123:attempt-1 -->';
  assert.equal(markers.workerFrom('widgets', claim), 'local');
  assert.equal(markers.workerFrom('widgets', `docs say ${claim}`), null);
  assert.equal(markers.workerFrom('widgets', '```\n' + claim + '\n```'), null);

  const released = '<!-- widgets-factory-claim-released-v3:issue-44:local:123:cancelled -->';
  assert.equal(markers.releasedIn('widgets', released), true);
  assert.equal(markers.releasedIn('widgets', `example: ${released}`), false);
  assert.equal(markers.releasedIn('widgets', '```\n' + released + '\n```'), false);
});

test('prose and fenced markers leave approved and ready labels unchanged', async () => {
  for (const body of [
    `Review policy docs: an owner writes this.\nExample format: widgets-factory-ready-v2:${HEAD}`,
    '```\n<!-- widgets-factory-review-v2:' + HEAD + ':changes-required -->\n```',
    '<!-- widgets-factory-review-v2:SHA:changes-required -->',
  ]) {
    const calls = [];
    const github = githubFor({
      labels: ['factory', 'factory:approved', 'factory:ready', 'factory:unowned'],
      setLabels: input => calls.push(input),
    });
    await reconcile({ github, context: issueComment({ body }) });
    for (const call of calls) {
      assert.ok(call.labels.includes('factory:approved'), body);
      assert.ok(call.labels.includes('factory:ready'), body);
      assert.ok(!call.labels.includes('factory:changes-requested'), body);
      assert.ok(!call.labels.includes('factory:ci'), body);
    }
  }
});

test('fenced legacy pass marker does not mint approval', async () => {
  const calls = [];
  const github = githubFor({
    labels: ['factory', 'factory:review', 'factory:unowned'],
    setLabels: input => calls.push(input),
  });
  await reconcile({
    github,
    context: issueComment({
      body: '```\n<!-- widgets-factory-review-v2:' + HEAD + ':pass -->\n```',
    }),
  });
  assert.ok(calls.every(call => !call.labels.includes('factory:approved')));
  assert.ok(calls.every(call => !call.labels.includes('factory:ci')));
});

test('untrusted actor marker comment performs no label write', async () => {
  const calls = [];
  const github = githubFor({
    labels: ['factory', 'factory:review', 'factory:unowned'],
    setLabels: input => calls.push(input),
  });
  await reconcile({
    github,
    context: issueComment({
      body: `<!-- widgets-factory-ready-v2:${HEAD} -->`,
      association: 'NONE',
      login: 'anonymous',
    }),
  });
  assert.deepEqual(calls, []);
});

test('well-formed ready marker from a trusted actor still applies', async () => {
  const calls = [];
  const github = githubFor({
    labels: ['factory', 'factory:review', 'factory:unowned'],
    setLabels: input => calls.push(input),
  });
  await reconcile({
    github,
    context: issueComment({ body: `<!-- widgets-factory-ready-v2:${HEAD} -->` }),
  });
  assert.equal(calls.length, 1);
  assert.ok(calls[0].labels.includes('factory:ready'));
});
