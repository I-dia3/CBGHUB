// Generates CBG Hub's Branch AI contract + vectors from Branch's OWN TypeScript (Branch c0c8aaf; Phase 13 Stage 3
// added the command wire schema, the command tools and the command limit; the tool-calling chat, its tools and rules;
// Stage 4, Fit & Ripple's schema and task; Phase 14 Stage 1, the Co-Writing Canvas's tools, rules and word cap;
// Stage 1A, the Writers' Room: persona v3, the Sandbox Lead's persona and rules, the side tools, caps and checks;
// Stage 1B, the Lead's notebook tools in lead_tools, the two that draft, and their caps).
// Run inside a throwaway Branch clone (never the working checkout), like branch-fixtures.test.ts:
//
//   cp <cbg-hub>/crates/branch_core/test-vectors/fixtures/generate/branch-ai-vectors.test.ts src/
//   CBG_HUB=<cbg-hub> npx vitest run src/branch-ai-vectors.test.ts
//
// Writes:
//   crates/branch_core/test-vectors/branch-ai.json   normalize / hash / fingerprint / verbatim vectors
//   crates/branch_core/test-vectors/branch-side.json Stage 1A side-call vectors (the prose check and the split)
//   server/app/ai/branch_contract.json               persona, schemas, limits, allowlists the server mirrors
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, it } from 'vitest';
import { PERSONA, PERSONA_VERSION, SPOKEN_SYSTEM } from './services/assistant/persona';
import { DIRECTNESS_NOTE } from './services/assistant/directness';
import { AGENT_CHOICES, KANU_NAME, SANDBOX_AGENT_NAME } from './services/assistant/agents';
import { LEAD_PERSONA, LEAD_PERSONA_VERSION, LEAD_SYSTEM, SIDE_SYSTEM } from './services/assistant/agentPrompts';
import {
  LEAD_ONLY_SIDE,
  LEAD_TOOLS,
  MEMORY_CAPS,
  RECALL_TOOL,
  SIDE_CAPS,
  SIDE_TOOLS,
  sideLooksLikeProse,
  splitSide,
} from './services/assistant/sideTools';
import { PAGE_CAPS, PAGE_DRAFT_TOOLS } from './services/assistant/pageTools';
import { STAGE_TOOL } from './services/assistant/stageTool';
import { COMMAND_RULES_3B, COMMAND_WIRE_SCHEMA, RIPPLE_SCHEMA, RIPPLE_TASK, WIRE_SCHEMA } from './services/assistant/wire';
import { COMMAND_EXTRA_FIELDS, MAX_COMMANDS, TOOL_TYPE } from './services/assistant/commands';
import { CHAT_SYSTEM, CHAT_TOOLS, MAX_TOOL_STEPS, PROSE_TOOL } from './services/assistant/tools';
import { CANVAS_MAX_WORDS, CANVAS_SYSTEM, CANVAS_TOOL, CANVAS_TOOLS } from './services/assistant/canvasTools';
import { COMMAND_TOOLS } from './types/Assistant';
import { EDIT_WORDS } from './services/assistant/proseEdit';
import { LIMITS } from './services/assistant/OutputValidator';
import { FINDINGS_SCHEMA } from './services/consultant/modelReview';
import { MODEL_FINDINGS_CAP } from './types/Consult';
import {
  CREATABLE,
  CREATE_FIELDS,
  ENTITY_NOUN,
  FIELD_ALLOWLIST,
  SHARED_TABLE_OF,
  STORY_TABLE_OF,
} from './services/assistant/fields';
import { createFingerprint, fieldFingerprint, hash, ideaFingerprint, normalize } from './services/assistant/suggestions';

const HUB = process.env.CBG_HUB!;

// The model-Finding quote rule, verbatim from services/consultant/modelReview.ts (validateModelFindings):
//   const text = typeof q.text === 'string' ? q.text.trim() : '';
//   if (scene && text.length >= 8 && (input.prose[scene.id] ?? '').includes(text)) ...
const verbatim = (prose: string, quote: string) => {
  const text = quote.trim();
  return text.length >= 8 && prose.includes(text);
};

const TEXTS = [
  '',
  'Mara',
  '  Mara  ',
  'The Hollow Reach',
  'THE HOLLOW—REACH!!',
  'Ünïcödé Çafé naïve',
  'Σίσυφος ΟΔΥΣΣΕΥΣ',
  'İstanbul',
  '日本語のテキスト、句読点。',
  'emoji 😀 in 🚀 text',
  'tabs\tand\nnewlines\r\nand   spaces',
  "it's a dog's life — isn't it?",
  'Ⅻ roman ½ fractions ２３ fullwidth',
  'á combining é',
  '﻿bom start',
  'x'.repeat(300),
];
const VALUES: unknown[] = ['A secret twin', ['memory', 'Loss'], ['a', 'b c'], null, undefined, 42, 3.5, '', 'Quote "this"'];

it('writes the Branch AI contract and vectors', () => {
  expect(PERSONA_VERSION).toBe(4);
  expect(LEAD_PERSONA_VERSION).toBe(2);
  const normalizeCases = [...TEXTS, ...VALUES.filter((v) => typeof v !== 'string')].map((v) => ({
    input: v === undefined ? { undefined: true } : v,
    normalized: normalize(v),
  }));
  const hashCases = TEXTS.map((t) => ({ input: t, hash: hash(t) }));
  const fingerprints = [
    ...['character', 'world', 'plot_node'].flatMap((type) =>
      VALUES.map((value) => ({
        kind: 'field',
        type,
        id: type === 'world' ? null : `${type}_1798761600000_abc`,
        field: 'description',
        value: value === undefined ? { undefined: true } : value,
        fingerprint: fieldFingerprint(type, type === 'world' ? null : `${type}_1798761600000_abc`, 'description', value),
      }))
    ),
    ...TEXTS.map((t) => ({ kind: 'create', type: 'character', name: t, fingerprint: createFingerprint('character', t) })),
    ...TEXTS.map((t) => ({ kind: 'idea', text: t, fingerprint: ideaFingerprint(t) })),
  ];
  const prose = 'Mara’s hands shook — not from cold.\nShe waited.\n\nThe bridge held. *Barely.* 😀 “Stay close,” Tobin said.';
  const quotes = [
    'The bridge held.',
    '  The bridge held.  ',
    'bridge',
    'The bridge broke.',
    'Mara’s hands shook',
    "Mara's hands shook",
    '“Stay close,” Tobin said.',
    'held. *Barely.* 😀',
    '',
    '\n\tShe waited.\n',
    'She waited.\n\nThe',
    '﻿The bridge held.',
  ].map((q) => ({ prose, quote: q, verbatim: verbatim(prose, q) }));

  writeFileSync(
    join(HUB, 'crates/branch_core/test-vectors/branch-ai.json'),
    JSON.stringify(
      { description: "Generated from Branch's TypeScript (suggestions.ts, modelReview.ts). Do not edit.", normalize: normalizeCases, hash: hashCases, fingerprints, verbatim: quotes },
      null,
      2
    ) + '\n'
  );
  // Stage 1A: side calls, checked the same way on both sides
  const speech = '“Stay close,” Tobin said. ';
  const narration = 'She walked to the river and waited. He crossed the bridge. They watched the water rise. I turned away and listened. ';
  const sideTexts = [
    '',
    'Short memo.',
    'Boss is exploring a Tobin betrayal; nothing is canon yet.',
    (speech + '“Not yet,” Mara whispered. ').repeat(6),
    narration.repeat(3),
    narration.repeat(3) + ' The Boss wants the scene and chapter kept.',
    (speech + 'Is it true? ').repeat(8),
    'x'.repeat(599),
    'A'.repeat(250),
  ];
  const sideProse = sideTexts.map((text) => ({ text, prose: sideLooksLikeProse(text) }));
  const call = (id: string, name: string, args: unknown) => ({ id, type: 'function' as const, function: { name, arguments: typeof args === 'string' ? args : JSON.stringify(args) } });
  const splitInputs = [
    [call('a', 'read_scene', { chapter: 1 }), call('b', 'post_desk_note', { text: 'Watch the river.' })],
    [call('a', 'mark_turn', { gist: 'Gist', remember: ['One', 'Two'] }), call('b', 'mark_turn', { gist: 'Again' })],
    [call('a', 'ask_boss', { question: 'Q1?' }), call('b', 'ask_boss', { question: 'Q2?', options: ['A', 'B'] }), call('c', 'ask_boss', { question: 'Q3?' })],
    [call('a', 'note_thought', { text: 'Risk.', kind: 'risk' }), call('b', 'note_thought', { text: 'Bad kind.', kind: 'joke' })],
    [1, 2, 3, 4, 5].map((i) => call(`n${i}`, 'post_desk_note', { text: `Memo ${i}` })),
    [call('a', 'post_desk_note', '{not json'), call('b', 'post_desk_note', { text: 'x'.repeat(601) }), call('c', 'post_desk_note', { text: (speech + '“Not yet,” Mara whispered. ').repeat(6) })],
    [call('a', 'post_desk_note', { text: 'Linked.', links: [{ entity_type: 'character', entity_id: 'c1' }], supersedes_id: 'dn_1' }), call('b', 'mark_turn', { gist: 'g', decisions: ['d'.repeat(161)] })],
    [call('a', 'ask_boss', { question: 'Q?', options: ['1', '2', '3', '4', '5'] }), call('b', 'ask_boss', { question: 'Why?', why: 'Because.' })],
  ];
  const sideSplit = splitInputs.flatMap((calls) => (['kanu', 'lead'] as const).map((agent) => ({ agent, calls, ...splitSide(calls, agent) })));
  writeFileSync(
    join(HUB, 'crates/branch_core/test-vectors/branch-side.json'),
    JSON.stringify({ description: "Generated from Branch's TypeScript (sideCheck.ts). Do not edit.", prose: sideProse, split: sideSplit }, null, 2) + '\n'
  );

  writeFileSync(
    join(HUB, 'server/app/ai/branch_contract.json'),
    JSON.stringify(
      {
        description: "Branch Phase 10/11/13/14/16 AI contract, generated from Branch's TypeScript. Do not edit; regenerate.",
        branch_commit: process.env.BRANCH_COMMIT ?? 'c0c8aaf',
        persona_version: PERSONA_VERSION,
        persona: PERSONA,
        // Phase 16 Stage B: added last to a chat whose reply will be read aloud
        spoken_system: SPOKEN_SYSTEM,
        directness_note: DIRECTNESS_NOTE,
        wire_schema: WIRE_SCHEMA,
        findings_schema: FINDINGS_SCHEMA,
        command_wire_schema: COMMAND_WIRE_SCHEMA,
        // Phase 13 Stage 4: Fit & Ripple (brainstorm|ripple)
        ripple_schema: RIPPLE_SCHEMA,
        ripple_task: RIPPLE_TASK,
        command_tools: COMMAND_TOOLS,
        command_tool_type: TOOL_TYPE,
        max_commands: MAX_COMMANDS,
        // Phase 13 Stage 3b: the names a command may give instead of an id, and the command rules both engines send
        command_extra_fields: Object.fromEntries(Object.entries(COMMAND_EXTRA_FIELDS).map(([k, v]) => [k, Object.keys(v ?? {})])),
        command_rules: COMMAND_RULES_3B,
        // The tool-calling chat (/ai/chat): the only tools the gateway forwards, exactly; the one offered only with an
        // attached passage; the chat rules both engines send; the most rounds of tool calls per writer turn
        chat_tools: CHAT_TOOLS,
        chat_prose_tool: PROSE_TOOL,
        chat_system: CHAT_SYSTEM,
        max_tool_steps: MAX_TOOL_STEPS,
        // Phase 14 Stage 1: the Co-Writing Canvas (/ai/chat mode "canvas"): its only tools (the reads + write_canvas),
        // the tool that exists only there, its rules both engines send, and the most words Kanu writes per turn
        canvas_tools: CANVAS_TOOLS,
        canvas_tool: CANVAS_TOOL,
        canvas_system: CANVAS_SYSTEM,
        canvas_max_words: CANVAS_MAX_WORDS,
        // Phase 14 Stage 1A: the Writers' Room. The agents' names (the platform names no agent itself), the Sandbox
        // Lead's persona and Desk rules, each agent's side rules, the side tools (and the ones only the Lead has),
        // recall_memory, the Lead's own tools (the reads, recall, write_canvas: never a canon tool), and the caps
        agent_names: { kanu: KANU_NAME, lead: SANDBOX_AGENT_NAME },
        // Phase 16 Stage B: the names a writer may choose for each agent (ChatIn.names), the default first
        agent_choices: AGENT_CHOICES,
        lead_persona_version: LEAD_PERSONA_VERSION,
        lead_persona: LEAD_PERSONA,
        lead_system: LEAD_SYSTEM,
        side_system: SIDE_SYSTEM,
        side_tools: SIDE_TOOLS,
        lead_only_side: LEAD_ONLY_SIDE,
        recall_tool: RECALL_TOOL,
        lead_tools: LEAD_TOOLS,
        side_caps: SIDE_CAPS,
        memory_caps: MEMORY_CAPS,
        // Phase 14 Stage 1B: the notebook tools that draft (create_page, write_page: the canvas's output ceiling) and
        // the caps Branch holds them to
        page_draft_tools: PAGE_DRAFT_TOOLS,
        page_caps: PAGE_CAPS,
        // Phase 14 Stage 1C: Send to Kanu's placement call (metadata only)
        stage_tool: STAGE_TOOL,
        edit_words: EDIT_WORDS,
        limits: LIMITS,
        model_findings_cap: MODEL_FINDINGS_CAP,
        field_allowlist: FIELD_ALLOWLIST,
        create_fields: Object.fromEntries(Object.entries(CREATE_FIELDS).map(([k, v]) => [k, Object.keys(v ?? {})])),
        creatable: CREATABLE,
        story_table_of: STORY_TABLE_OF,
        shared_table_of: SHARED_TABLE_OF,
        entity_noun: ENTITY_NOUN,
      },
      null,
      2
    ) + '\n'
  );
});
