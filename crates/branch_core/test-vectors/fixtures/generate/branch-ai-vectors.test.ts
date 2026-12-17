// Generates CBG Hub's Branch AI contract + vectors from Branch's OWN TypeScript (Branch c0c8aaf; Phase 13 Stage 3
// added the command wire schema, the command tools and the command limit; the tool-calling chat, its tools and rules;
// Stage 4, Fit & Ripple's schema and task; Phase 14 Stage 1, the Co-Writing Canvas's tools, rules and word cap).
// Run inside a throwaway Branch clone (never the working checkout), like branch-fixtures.test.ts:
//
//   cp <cbg-hub>/crates/branch_core/test-vectors/fixtures/generate/branch-ai-vectors.test.ts src/
//   CBG_HUB=<cbg-hub> npx vitest run src/branch-ai-vectors.test.ts
//
// Writes:
//   crates/branch_core/test-vectors/branch-ai.json   normalize / hash / fingerprint / verbatim vectors
//   server/app/ai/branch_contract.json               persona, schemas, limits, allowlists the server mirrors
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, it } from 'vitest';
import { DIRECTNESS_NOTE, PERSONA, PERSONA_VERSION } from './services/assistant/persona';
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
  expect(PERSONA_VERSION).toBe(2);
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
  writeFileSync(
    join(HUB, 'server/app/ai/branch_contract.json'),
    JSON.stringify(
      {
        description: "Branch Phase 10/11/13 AI contract, generated from Branch's TypeScript. Do not edit; regenerate.",
        branch_commit: process.env.BRANCH_COMMIT ?? 'c0c8aaf',
        persona_version: PERSONA_VERSION,
        persona: PERSONA,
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
