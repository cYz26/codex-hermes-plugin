import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Requires Node for the browser logic contract")
class ConsoleFrontendTests(unittest.TestCase):
    def test_console_renders_process_approvals_diff_and_guards_writes(self):
        html = (Path(__file__).resolve().parents[1] / "desktop/console.html").read_text(encoding="utf-8")
        script = re.search(r'<script nonce="[^"]+">(.*?)</script>', html, re.S)[1]
        script = (
            script
            .replace("__TOKEN_JSON__", '"synthetic-console-token"')
            .replace("__BOOTSTRAP_JSON__", '{"mode":"SSH (devbox)","base_url":"http://127.0.0.1:18765"}')
        )
        harness = r'''
const vm = require('vm'), assert = require('assert');
class ClassList {
  constructor(owner) { this.owner = owner; }
  toggle(name, force) {
    const set = new Set((this.owner.className || '').split(' ').filter(Boolean));
    if (force) set.add(name); else set.delete(name);
    this.owner.className = [...set].join(' ');
  }
}
class Element {
  constructor(tag, id = '') {
    this.tag = tag; this.id = id; this.children = []; this.disabled = false; this.hidden = false;
    this.dataset = {}; this.style = {}; this.className = ''; this.value = ''; this.textContent = '';
    this.classList = new ClassList(this);
  }
  get firstChild() { return this.children[0] || null; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute(k, v) { this[k] = v; }
}
const ids = new Map();
const tabs = ['process', 'approvals', 'knowledge', 'reports'].map(name => {
  const b = new Element('button'); b.className = 'tab'; b.dataset.tab = name; return b;
});
const subviews = ['timeline', 'turns'].map(name => {
  const b = new Element('button'); b.className = 'chip'; b.dataset.subview = name; return b;
});
const kinds = ['all', 'review'].map(name => {
  const b = new Element('button'); b.className = 'chip'; b.dataset.kind = name; return b;
});
const skillStates = ['all', 'published'].map(name => {
  const b = new Element('button'); b.className = 'chip'; b.dataset.skillState = name; return b;
});
const document = {
  hidden: false,
  getElementById(id) { if (!ids.has(id)) ids.set(id, new Element('div', id)); return ids.get(id); },
  createElement(tag) { return new Element(tag); },
  querySelectorAll(sel) {
    if (sel === 'button.tab') return tabs;
    if (sel === '[data-subview]') return subviews;
    if (sel === '[data-kind]') return kinds;
    if (sel === '[data-skill-state]') return skillStates;
    return [];
  }
};
function flatten(node) { return [node, ...node.children.flatMap(flatten)]; }
function fullText(node) { return (node.textContent || '') + node.children.map(fullText).join(''); }

let confirmOk = false;
const calls = [];
const blocked = new Map();
const timers = new Map();
let nextTimer = 0;
function pauseResponse(path) {
  let release;
  blocked.set(path, new Promise(resolve => { release = resolve; }));
  return () => { blocked.delete(path); release(); };
}
const overview = {
  runtime: {worker: {online: true, state: 'idle', pid: 100, learning_api: 1}, model: {active_model: 'ark:gpt-6-2-sol', effort: 'medium'},
            codex_capture: {state: 'interrupted', issue: 'authorization', hook_state: 'authorization',
                            trusted_hooks: 0, expected_hooks: 7, checked_at: 1796492400},
            publication_policy: 'autonomous', publication_policy_enabled: true, update: {mode: 'auto', state: 'current', current: 'v0.23.6'}},
  pipeline: {total_turns: 42, pending_events: 1, incomplete_turns: 1, queued_reviews: 1, uncertain_reviews: 4, applications: {verified: 2}},
  counts: {reviews_7d: 5, reviews_total: 20, applied_changes_7d: 4, applied_changes_total: 15, reviews_failed_7d: 0,
           pending_memory: 1, pending_publication: 0, pending_total: 1, rollbacks: 1, published_skills: 3, open_retries: 2},
  projects: [{path: '/proj-a', name: 'proj-a', review_count: 5, pending_total: 1},
             {path: '/proj-b', name: 'proj-b', review_count: 0, pending_total: 0}],
  retries: [
    {attempt_id: 'att-1', project_name: 'proj-a', state: 'waiting', reason: 'timeout', updated: 1700000000},
    {attempt_id: 'att-2', project_name: 'proj-a', state: 'blocked', reason: 'non_transient', updated: 1699999000},
  ],
  digests: [{date: '2026-12-03', preview: '复盘 10 轮'}],
};
const timeline = {
  items: [{
    seq: 10, id: 'r1', kind: 'review.finished', created: 1700000000, project_name: 'proj-a',
    run_status: 'completed', reason: 'native_threshold', executor: 'Codex App', duration_seconds: 12.5,
    summary: '<script>alert(1)</script>已学习新规则',
    applied_entities: ['skill:demo-skill'], staged_entities: [], refused_count: 0, refused_reasons: [],
    usage: {model: 'ark:gpt-6-2-sol', input_tokens: 1000, output_tokens: 200},
    stages: {trigger: {reason: 'native_threshold', turns: 3}, review: {model: 'ark:gpt-6-2-sol', duration_seconds: 12.5, api_calls: 2},
             write: {applied: 1, staged: 0, refused: 0}, publication: [{name: 'demo-skill', state: 'published', applications: 2}], recall: {applications: 2}},
    receipt: '回执全文',
  }],
  has_more: false, next_before: null,
};
const approvals = {
  publication_policy: 'autonomous', publication_policy_enabled: true,
  groups: [{
    project: '/proj-a', name: 'proj-a',
    memory: {
      review_revision: 'f'.repeat(64), decisions: [],
      proposals: [{
        id: '11111111', revision: 'a'.repeat(64), state: 'pending', summary: '更新记忆', reason: '等待审核',
        can_approve: true, can_reject: true,
        operations: [{action: 'patch', before: '每 30 分钟检查', after: '每 60 分钟检查'}],
      }],
    },
    publication: {
      candidates: [], decisions: [],
      rollbacks: [{name: 'demo-skill', version: 'v2', previous_version: 'v1', revision: 'b'.repeat(64)}],
    },
  }],
};
const knowledge = {
  skills: [{name: 'demo-skill', state: 'published', origin_names: ['proj-a'], current_version: 'v2', files: ['SKILL.md'], applications: 2, verified: 1}],
  memory_counts: [{name: 'proj-a', count: 3}],
  recent_applications: [],
};
const digest = {date: '2026-12-03', available: [{date: '2026-12-03', preview: '复盘 10 轮'}], content: '# 日报\n\n- 复盘 10 轮。'};
const turns = {
  turns: [
    {
      source: {project: '/proj-a', executor: 'Codex App', chat: '01a25e00-1111-2222', turn: '01a25e03-3333-4444'},
      capture: {events: 12, first_at: 1700000000},
      consumption: {state: 'consumed', pending_events: 0, backlog_seconds: 0},
      execution: {turn_status: 'completed'},
      dialogue_signal: ['user_correction'],
      review: {state: 'completed', reason: 'native_threshold', writes: {applied: 1, staged: 0}},
      recall: {mcp_recommendations: [], body_deliveries: [], application_evidence: []},
      context: {
        body_status: 'available',
        task: '<img onerror=alert(1)>核对复盘档位配置',
        task_full: '<img onerror=alert(1)>核对复盘档位配置并检查所有备选模型可用性',
        quote: '主复盘档位调整为 high',
        assistant: '已切换为 high 并完成服务重启。',
        tool_count: 8,
        relation: {kind: 'sidechat', parent_chat: '01a22bda-parent'},
        review: {
          reason: 'native_threshold',
          summary: '已更新运行时配置核查技能，补充档位回读步骤。',
          summary_full: '已更新运行时配置核查技能，补充档位回读步骤与备选探针校验。',
          batch_turns: 2,
          parent_turns: 1,
          applied_entities: ['skill:runtime-check'],
          staged_entities: [],
          no_change: false,
        },
      },
    },
    {
      source: {project: '/proj-a', executor: 'Codex App', chat: '01a25e05-5555-6666', turn: '01a25e05-7777-8888'},
      capture: {events: 3, first_at: 1700000100},
      consumption: {state: 'consumed', pending_events: 0, backlog_seconds: 0},
      execution: {turn_status: 'completed'},
      dialogue_signal: [],
      review: {state: 'awaiting_review'},
      recall: {mcp_recommendations: [], body_deliveries: [], application_evidence: []},
      context: {body_status: 'workflow_only', task: null, assistant: null, tool_count: 0, review: null},
    },
  ],
  total_returned: 2,
  codex_skill_hints: true,
};
for (const [status, admission, pending, state] of [
  ['running', 'awaiting_terminal_evidence', 1, 'not_observed'],
  ['running', 'awaiting_terminal_evidence', 0, 'not_observed'],
  ['incomplete', 'awaiting_terminal_evidence', 0, 'not_observed'],
  ['interrupted', 'awaiting_input', 0, 'not_observed'],
  ['completed', 'admitted', 0, 'queued'],
]) {
  turns.turns.push({
    ...turns.turns[1], capture: {events: 4751}, admission: {state: admission},
    consumption: {state: pending ? 'pending' : 'consumed', pending_events: pending},
    execution: {turn_status: status, terminal_hook: status === 'incomplete' ? 'Stop' : null},
    review: {state},
  });
}
turns.total_returned = turns.turns.length;
const rejectRequest = 'c'.repeat(64);
let rejectState = 'queued';
let overflowApproval = false;

const context = {
  document, TextEncoder, URLSearchParams,
  confirm: () => confirmOk,
  prompt: () => 'closed',
  setTimeout: (callback, delay) => { timers.set(++nextTimer, {callback, delay}); return nextTimer; },
  clearTimeout: id => timers.delete(id), setInterval: () => 1,
  fetch: async (path, options) => {
    calls.push({path, method: options.method || 'GET', headers: options.headers, body: options.body});
    assert.strictEqual(options.headers['X-Hermes-Console-Token'], 'synthetic-console-token');
    if (blocked.has(path)) await blocked.get(path);
    if (options.method === 'POST') {
      const {action} = JSON.parse(options.body);
      if (action === 'memory_approve' && overflowApproval) {
        approvals.groups[0].memory.proposals[0].compaction_requests = [{state:'queued', operation:null}];
        return {ok: true, json: async () => ({state:'compaction_queued', compaction:{state:'queued'}})};
      }
      return {ok: true, json: async () => action === 'memory_reject'
        ? {state: 'queued', request_id: rejectRequest} : {state: 'ok'}};
    }
    if (path.startsWith('/api/memory-decisions?')) {
      assert.strictEqual(new URL(path, 'http://127.0.0.1:18765').searchParams.get('request_id'), rejectRequest);
      return {ok: true, json: async () => ({decisions: [{id: rejectRequest, decision: 'reject', state: rejectState}]})};
    }
    if (path.startsWith('/api/overview')) return {ok: true, json: async () => overview};
    if (path.startsWith('/api/timeline')) return {ok: true, json: async () => timeline};
    if (path.startsWith('/api/turns')) return {ok: true, json: async () => turns};
    if (path.startsWith('/api/approvals')) return {ok: true, json: async () => approvals};
    if (path.startsWith('/api/knowledge')) {
      const project = new URL(path, 'http://127.0.0.1:18765').searchParams.get('project');
      const data = project ? {...knowledge, skills: [{...knowledge.skills[0], name: 'skill-from-' + project.slice(1)}]} : knowledge;
      return {ok: true, json: async () => data};
    }
    if (path.startsWith('/api/digest')) return {ok: true, json: async () => digest};
    return {ok: true, json: async () => ({})};
  }
};
vm.runInNewContext(JSON.parse(require('fs').readFileSync(0, 'utf8')), context);
const tick = () => new Promise(r => setImmediate(r));
(async () => {
  await tick(); await tick();
  // Initial load renders overview + timeline safely (XSS escaped as textContent)
  assert(calls.some(c => c.path === '/api/overview'));
  assert(calls.some(c => c.path.startsWith('/api/timeline')));
  const tlBox = document.getElementById('timeline-list');
  assert(fullText(tlBox).includes('<script>alert(1)</script>已学习新规则'));
  assert(!flatten(tlBox).some(n => n.tag === 'script'));
  assert.strictEqual(document.getElementById('tab-approvals-badge').textContent, '1');

  // Switch to live turns subview and verify task/review context rendering & XSS safety
  subviews[1].onclick(); await tick(); await tick();
  const turnsBox = document.getElementById('turns-list');
  const turnsText = fullText(turnsBox);
  assert(turnsText.includes('来源与上下文'));
  assert(turnsText.includes('<img onerror=alert(1)>核对复盘档位配置'));
  assert(!flatten(turnsBox).some(n => n.tag === 'img'));
  assert(turnsText.includes('分支对话'));
  assert(turnsText.includes('用户纠偏'));
  assert(turnsText.includes('8 次工具'));
  assert(turnsText.includes('主复盘档位调整为 high'));
  assert(turnsText.includes('已更新运行时配置核查技能'));
  assert(turnsText.includes('同批 2 回合'));
  assert(turnsText.includes('含 1 条父上下文'));
  assert(turnsText.includes('更新 skill:runtime-check'));
  assert(turnsText.includes('展开完整上下文'));
  assert(turnsText.includes('仅保留流程元数据'));
  for (const phrase of ['待消费 1 条', '共采集 4751 条事件', '等待消费完成', '等待回合结束',
                        '缺少请求内容', '执行结果待核实', '复盘已排队', '等待触发复盘']) {
    assert(turnsText.includes(phrase), phrase);
  }
  assert(!turnsText.includes('待消费 4751'));
  subviews[0].onclick(); await tick(); await tick();
  assert.match(document.getElementById('worker-badge').textContent, /后台在线/);
  const captureBadge = document.getElementById('capture-badge');
  assert.strictEqual(captureBadge.textContent, '采集中断 · Hooks 待授权');
  assert.match(captureBadge.title, /设置 → Hooks/);

  // A slow approvals response must not block the next tab or re-read the overview.
  const releaseApprovals = pauseResponse('/api/approvals');
  const clickStart = calls.length;
  tabs[1].onclick(); await tick();
  assert(calls.slice(clickStart).some(c => c.path === '/api/approvals'));
  tabs[2].onclick(); await tick(); await tick();
  assert(fullText(document.getElementById('knowledge-skills')).includes('demo-skill'));
  assert(!calls.slice(clickStart).some(c => c.path.startsWith('/api/overview')));
  releaseApprovals();
  await tick();

  // Switch to approvals tab, check diff marks and confirmation guard
  tabs[1].onclick();
  await tick(); await tick();
  const appBox = document.getElementById('approvals-container');
  const fixture = approvals.groups[0].memory.proposals[0];
  approvals.groups[0].memory.proposals.push({...fixture, id: '22222222', summary: '保留原文的草稿', background_only: true});
  tabs[1].onclick(); await tick(); await tick();
  const background = flatten(appBox).find(n => n.tag === 'details' && n.children[0]?.textContent === '后台整理（1）');
  assert(background && !background.open && fullText(background).includes('保留原文的草稿'));
  assert(document.getElementById('approvals-summary').textContent.includes('待你审批 1 项 · 后台整理 1 份'));
  approvals.groups[0].memory.proposals.pop();
  const singleOperation = fixture.operations;
  fixture.operations = [
    {...singleOperation[0], can_approve_separately: true},
    {action: 'add', after: '新增条目', can_approve_separately: true, approval_space_needed: 21},
  ];
  fixture.approval_capacity = {used_chars: 2192, projected_chars: 2221, limit_chars: 2200, shortfall_chars: 21};
  tabs[1].onclick(); await tick(); await tick();
  assert(fullText(appBox).includes('批准后预计 2,221 / 2,200 个字符，还需缩短 21 个字符。'));
  const buttons = label => flatten(appBox).filter(n => n.tag === 'button' && n.textContent === label);
  const [batchApprove] = buttons('批准全部待审条目');
  assert(batchApprove.disabled);
  assert.deepStrictEqual(buttons('批准此条').map(n => n.disabled), [false, true]);
  confirmOk = true;
  await batchApprove.onclick();
  assert.strictEqual(calls.filter(c => c.method === 'POST').length, 0);

  fixture.operations = singleOperation;
  fixture.approval_capacity = {used_chars: 2192, projected_chars: 1505, limit_chars: 2200, shortfall_chars: 0};
  tabs[1].onclick(); await tick(); await tick();
  assert(fullText(appBox).includes('批准后预计 1,505 / 2,200 个字符。'));
  const marks = flatten(appBox).filter(n => n.tag === 'mark').map(fullText);
  assert.deepStrictEqual(marks, ['30', '60']);
  const approveBtn = flatten(appBox).find(n => n.tag === 'button' && n.textContent === '批准此修改');
  const rollbackBtn = flatten(appBox).find(n => n.tag === 'button' && n.textContent === '撤回自动共享');
  assert(approveBtn && !approveBtn.disabled && rollbackBtn);
  confirmOk = false;
  await approveBtn.onclick();
  assert.strictEqual(calls.filter(c => c.method === 'POST').length, 0);
  confirmOk = true;
  await approveBtn.onclick();
  await rollbackBtn.onclick();
  const posts = calls.filter(c => c.method === 'POST').map(c => JSON.parse(c.body));
  assert.deepStrictEqual(posts, [
    {action: 'memory_approve', project: '/proj-a', id: '11111111', revision: 'a'.repeat(64)},
    {action: 'publication_rollback', project: '/proj-a', name: 'demo-skill', revision: 'b'.repeat(64)},
  ]);

  overflowApproval = true;
  fixture.can_compact = true;
  fixture.operations = [singleOperation[0], {action: 'add', after: '新增记忆'}];
  fixture.approval_capacity = {used_chars: 2192, projected_chars: 2221, limit_chars: 2200, shortfall_chars: 21};
  tabs[1].onclick(); await tick(); await tick();
  const [prepareBatch] = buttons('批准全部待审条目');
  assert(!prepareBatch.disabled);
  await prepareBatch.onclick();
  assert.match(document.getElementById('toast').textContent, /Hermes 正在整理记忆/);
  assert(buttons('批准全部待审条目')[0].disabled);
  fixture.revision = 'd'.repeat(64);
  fixture.operations = singleOperation;
  fixture.approval_capacity = {used_chars: 2192, projected_chars: 1505, limit_chars: 2200, shortfall_chars: 0};
  fixture.compaction_requests = [];
  fixture.compaction_draft = {source_id: fixture.id, operation: null};
  overflowApproval = false;
  tabs[1].onclick(); await tick(); await tick();
  assert(fullText(appBox).includes('Hermes 已整理记忆，请核对差异后批准。'));
  assert(!buttons('批准此修改')[0].disabled);

  // A queued discard may take longer than the first refresh. Keep the card and count
  // until the owner removes it, then update both without a manual refresh.
  const reject = flatten(appBox).find(n => n.tag === 'button' && n.textContent === '丢弃提案');
  const discarding = reject.onclick();
  await tick(); await tick();
  assert.match(document.getElementById('toast').textContent, /后台处理/);
  assert(fullText(appBox).includes('更新记忆'));
  assert.strictEqual(document.getElementById('tab-approvals-badge').textContent, '1');
  rejectState = 'rejected';
  approvals.groups[0].memory.proposals = [];
  overview.counts.pending_memory = overview.counts.pending_total = 0;
  const poll = [...timers.values()].find(item => item.delay === 2000);
  assert(poll, 'No follow-up scheduled for the queued discard');
  poll.callback();
  await discarding;
  assert.match(document.getElementById('toast').textContent, /已丢弃该提案/);
  assert(!fullText(appBox).includes('更新记忆'));
  assert(document.getElementById('tab-approvals-badge').hidden);
  assert.strictEqual(calls.filter(c => c.method === 'POST' && JSON.parse(c.body).action === 'memory_reject').length, 1);

  approvals.publication_policy = 'tiered';
  approvals.groups[0].publication.candidates = [
    {name:'local', version:'v1', revision:'e'.repeat(64), tier_label:'第一档', can_delegate:true, resources:[]},
    {name:'platform', version:'v2', revision:'f'.repeat(64), tier_label:'第二档', can_delegate:false, resources:[]},
  ];
  tabs[1].onclick(); await tick(); await tick();
  const delegates = buttons('批准并让同类以后自动处理');
  assert.strictEqual(delegates.length, 1);
  assert(fullText(appBox).includes('第二档'));
  await delegates[0].onclick();
  assert(calls.some(c => c.method === 'POST' && JSON.parse(c.body).action === 'publication_delegate'
    && JSON.parse(c.body).name === 'local' && JSON.parse(c.body).revision === 'e'.repeat(64)));
  approvals.publication_policy = 'tiered_dual';
  approvals.groups[0].publication.local_rules = [{name:'platform',class:'second',state:'manual'}];
  tabs[1].onclick(); await tick(); await tick();
  assert.strictEqual(document.getElementById('policy-select').value, 'tiered_dual');
  assert(fullText(appBox).includes('同来源第二档已收紧'));
  assert.strictEqual(buttons('批准并让同类以后自动处理').length, 1);

  // Switch to knowledge & reports tabs
  tabs[2].onclick(); await tick(); await tick();
  assert(fullText(document.getElementById('knowledge-skills')).includes('demo-skill'));
  tabs[3].onclick(); await tick(); await tick();
  assert(fullText(document.getElementById('digest-content')).includes('复盘 10 轮'));
  const retriesBox = document.getElementById('retries-container');
  assert(fullText(retriesBox).includes('非瞬时错误'));
  assert(flatten(retriesBox).some(n => n.tag === 'button' && n.textContent === '核对后关闭'));

  // Project-specific results must render independently of the overview and ignore late responses.
  tabs[2].onclick(); await tick(); await tick();
  const releaseOldProject = pauseResponse('/api/knowledge?project=%2Fproj-a');
  const releaseOverview = pauseResponse('/api/overview?project=%2Fproj-b');
  const projectSelect = document.getElementById('project-select');
  projectSelect.onchange({target: {value: '/proj-a'}});
  await tick();
  assert(!fullText(document.getElementById('knowledge-skills')).includes('demo-skill'));
  projectSelect.onchange({target: {value: '/proj-b'}});
  await tick(); await tick();
  assert(fullText(document.getElementById('knowledge-skills')).includes('skill-from-proj-b'));
  releaseOldProject();
  releaseOverview();
  await tick(); await tick();
  assert(fullText(document.getElementById('knowledge-skills')).includes('skill-from-proj-b'));
  assert(!fullText(document.getElementById('knowledge-skills')).includes('skill-from-proj-a'));
})().catch(err => { console.error(err); process.exit(1); });
'''
        result = subprocess.run(
            ["node", "-e", harness],
            input=json.dumps(script),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
