import { describe, expect, it } from "vitest";
import {
  countEntries, groupGuardrailEvents, guardrailActionCounts, humanizeKey,
} from "../src/lib/structured-data";

describe("structured rendering helpers (demo polish)", () => {
  it("collapses repeated guardrail events into counted groups, non-pass first", () => {
    const items = [
      ...Array.from({ length: 17 }, () => ({
        layer: "tool", action: "pass", policy: "tool_guardrail_clean", decision_id: "dec_1",
      })),
      ...Array.from({ length: 11 }, () => ({
        layer: "retriever", action: "pass", policy: "bedrock_apply_guardrail", decision_id: "dec_1",
      })),
      { layer: "output", action: "block", policy: "japanese_and_english_grounding_entailment", decision_id: "dec_1" },
      { layer: "hitl", action: "escalate", policy: "hitl_human_approval_gate", decision_id: "dec_1" },
      { layer: "tool", action: "pass", policy: "tool_guardrail_clean", decision_id: "dec_2" },
    ];
    const groups = groupGuardrailEvents(items);
    expect(groups).toHaveLength(5);
    expect(groups[0]).toMatchObject({ action: "block", count: 1 });
    expect(groups[1]).toMatchObject({ action: "escalate", count: 1 });
    expect(groups.find((g) => g.policy === "tool_guardrail_clean" && g.decisionId === "dec_1")?.count).toBe(17);
    expect(guardrailActionCounts(items)).toEqual([["block", 1], ["escalate", 1], ["pass", 29]]);
  });

  it("sorts count maps largest-first and ignores non-numbers", () => {
    expect(countEntries({ staff: 6, company: 2, model_release: 7, junk: "x" })).toEqual([
      ["model_release", 7], ["staff", 6], ["company", 2],
    ]);
    expect(countEntries(null)).toEqual([]);
  });

  it("humanizes payload keys for labels", () => {
    expect(humanizeKey("chunks_by_entity_type")).toBe("Chunks by entity type");
    expect(humanizeKey("tenant_id")).toBe("Tenant ID");
    expect(humanizeKey("p95_ms")).toBe("P95 ms");
  });
});
