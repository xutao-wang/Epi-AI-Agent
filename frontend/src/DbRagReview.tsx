import { useState } from "react";
import {
  initialSelectedKeys,
  nextConceptIndex,
  selectedKeysForApproval,
} from "./reviewSelection";
import type {
  ActiveInterrupt,
  ResumeInterruptPayload,
  ReviewColumn,
  ReviewDataLinkage,
  ReviewFilter,
  ReviewGroup,
  ReviewReduction,
} from "./types";

type DatasetPlanInterrupt = Extract<
  ActiveInterrupt,
  { type: "dataset_plan_review" }
>;

export type ReviewMode = "step" | "all";

interface Props {
  disabled?: boolean;
  interrupt: DatasetPlanInterrupt;
  onDecision: (payload: ResumeInterruptPayload) => void;
  onReviewModeChange?: (mode: ReviewMode) => void;
  reviewMode?: ReviewMode;
}

function columnLabel(column: {
  table: string;
  column: string;
}): string {
  return `${column.table} · ${column.column}`;
}

function conditionText(filter: ReviewFilter) {
  const conditions = filter.value_constraints?.map(({ column, operator, value, values }) => {
    if (value === null && (operator === "=" || operator === "!=")) {
      return `${column} IS ${operator === "!=" ? "NOT " : ""}NULL`;
    }
    const operand = values ? `(${values.join(", ")})` : value;
    return [column, operator, operand].filter((part) => part !== undefined).join(" ");
  });
  return conditions?.join(" and ") || filter.predicate || filter.description;
}

function RepeatedRecords({ rules }: { rules: ReviewReduction[] }) {
  if (!rules.length) return null;
  return (
    <section className="db-rag-filter-summary" aria-label="Repeated records">
      <h3>Repeated records</h3>
      <ul>
        {rules.map((rule, index) => {
          const keys = rule.group_by.map((field) => field.column);
          const ties = rule.tie_breakers?.map((field) => field.column);
          const conditions = rule.filters?.map(conditionText).filter(Boolean).join(" and ");
          return (
            <li key={index}>
              <strong>{rule.table}</strong>
              {keys.length ? <span>Group by {keys.join(", ")}</span> : null}
              {rule.strategy === "any_match" ? (
                <span>Flag the group if any record matches {conditions || "the specified conditions"}.</span>
              ) : null}
              {rule.strategy === "first" && rule.order_by ? (
                <span>
                  Keep the first record ordered by {rule.order_by.column}.
                  {ties?.length ? ` Break ties using ${ties.join(", ")}.` : ""}
                </span>
              ) : null}
              {rule.aggregates?.map((item) => (
                <span key={item.field.column}>{item.function.toUpperCase()}({item.field.column})</span>
              ))}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export default function DbRagReview(props: Props) {
  // Refetches recreate the group objects, even when the decision is unchanged.
  return <PlanDraft key={props.interrupt.id} {...props} />;
}

function PlanDraft({
  disabled = false,
  interrupt,
  onDecision,
  onReviewModeChange,
  reviewMode,
}: Props) {
  const groups = interrupt.view.concept_groups;
  const filters = interrupt.view.filters;
  const { cycles = [], warnings = [], technical_details: technicalDetails } = interrupt.view;
  const requiredFields = interrupt.view.required_fields ?? [];
  const dataLinkage: ReviewDataLinkage = {
    relationships: interrupt.view.joins,
  };
  const [conceptIndex, setConceptIndex] = useState(0);
  const [feedback, setFeedback] = useState("");
  const [feedbackError, setFeedbackError] = useState("");
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(
    () => initialSelectedKeys(groups),
  );
  const [localMode, setLocalMode] = useState<ReviewMode>("step");
  const activeMode = reviewMode ?? localMode;
  const setMode = onReviewModeChange ?? setLocalMode;

  const approvedKeys = selectedKeysForApproval(selectedKeys);
  const currentGroup = groups[conceptIndex];

  function toggle(key: string) {
    setSelectedKeys((current) => {
      const next = new Set(current);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  }

  function renderColumn(column: ReviewColumn) {
    const optionalRequested =
      column.roles.length === 1 && column.roles[0] === "requested";
    if (!optionalRequested) {
      return (
        <div className="db-rag-required-provenance" key={column.key}>
          <strong>{columnLabel(column)}</strong>
          <span>Required by the current draft.</span>
        </div>
      );
    }
    return (
      <label className="db-rag-column-option" key={column.key}>
        <input
          aria-label={columnLabel(column)}
          checked={selectedKeys.has(column.key)}
          disabled={disabled}
          onChange={() => toggle(column.key)}
          type="checkbox"
        />
        <span>
          <strong>{columnLabel(column)}</strong>
          {column.description ? <span>{column.description}</span> : null}
        </span>
      </label>
    );
  }

  function renderGroup(group: ReviewGroup) {
    return (
      <article className="db-rag-concept-card" key={group.concept_id}>
        <h3>{group.concept_label}</h3>
        <div className="db-rag-column-list">
          {group.columns.map(renderColumn)}
        </div>
        {group.unresolved_reason ? <p>{group.unresolved_reason}</p> : null}
      </article>
    );
  }

  function revise() {
    const trimmed = feedback.trim();
    if (!trimmed) {
      setFeedbackError("Please enter revision feedback.");
      return;
    }
    setFeedbackError("");
    onDecision({
      action: "revise",
      feedback: trimmed,
      selected_column_keys: approvedKeys,
      ...(activeMode === "step" && currentGroup
        ? { review_concept_id: currentGroup.concept_id }
        : {}),
    });
  }

  if (!currentGroup) {
    return (
      <section className="db-rag-review-panel">
        <h2>Review dataset plan</h2>
        <p>No review groups are available.</p>
      </section>
    );
  }

  const visibleGroups = activeMode === "all" ? groups : [currentGroup];
  const isFinalConcept = conceptIndex === groups.length - 1;

  return (
    <section className="db-rag-review-panel" aria-labelledby="db-rag-heading">
      <header className="db-rag-review-header">
        <div>
          <h2 id="db-rag-heading">Review dataset plan</h2>
          <p>{interrupt.view.goal}</p>
          {cycles.length > 0 ? (
            <p className="db-rag-review-cycles">Selected releases · {cycles.join(" · ")}</p>
          ) : null}
          {warnings.length > 0 ? (
            <ul className="db-rag-review-warnings" aria-label="Scientific warnings">
              {warnings.map((warning) => <li key={warning}>{warning}</li>)}
            </ul>
          ) : null}
        </div>
        <div className="db-rag-review-mode" aria-label="DB-RAG review mode">
          <button
            aria-pressed={activeMode === "step"}
            disabled={disabled}
            onClick={() => setMode("step")}
            type="button"
          >
            Step by step
          </button>
          <button
            aria-pressed={activeMode === "all"}
            disabled={disabled}
            onClick={() => setMode("all")}
            type="button"
          >
            All concepts
          </button>
        </div>
      </header>

      {interrupt.view.row_definition?.trim() ? (
        <section className="db-rag-filter-summary">
          <h3>Unit of analysis</h3>
          <div>{interrupt.view.row_definition}</div>
        </section>
      ) : null}
      <RepeatedRecords rules={interrupt.view.reductions ?? []} />

      {technicalDetails ? (
        <details className="db-rag-technical-details" key={interrupt.id}>
          <summary>Technical details</summary>
          <p>{technicalDetails}</p>
        </details>
      ) : null}

      {visibleGroups.map(renderGroup)}

      {filters.length ? (
        <section className="db-rag-filter-summary">
          <h3>Filters</h3>
          <ul>
            {filters.map((filter, index) => (
              <li key={index}>
                {filter.description || filter.predicate || JSON.stringify(filter)}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {requiredFields.length ? (
        <section className="db-rag-linkage-section">
          <h3>Required identifiers</h3>
          <div className="db-rag-column-list">
            {requiredFields.map((field) => (
              <div className="db-rag-required-provenance" key={field.key}>
                <strong>{columnLabel(field)}</strong>
                <span>{field.label}</span>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      {dataLinkage.relationships.length ? (
        <section className="db-rag-linkage-section">
          <h3>Data linkage</h3>
          <ul>
            {dataLinkage.relationships.map((relationship, index) => (
              <li key={`${relationship.left_table}-${index}`}>
                {relationship.key_pairs.length
                  ? relationship.key_pairs.map((pair) => (
                      <span key={`${pair.left_column}-${pair.right_column}`}>
                        {relationship.left_table} · {pair.left_column} ↔{" "}
                        {relationship.right_table} · {pair.right_column}
                      </span>
                    ))
                  : `${relationship.left_table} to ${relationship.right_table}`}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {interrupt.view.unresolved_scientific_choices.length ? (
        <section>
          <h3>Unresolved scientific choices</h3>
          <ul>
            {interrupt.view.unresolved_scientific_choices.map((choice) => (
              <li key={choice}>{choice}</li>
            ))}
          </ul>
        </section>
      ) : null}

      <label className="db-rag-feedback">
        <span>Revision feedback</span>
        <textarea
          disabled={disabled}
          onChange={(event) => setFeedback(event.target.value)}
          rows={4}
          value={feedback}
        />
      </label>
      {feedbackError ? <p role="alert">{feedbackError}</p> : null}
      {approvedKeys.length === 0 ? (
        <p className="db-rag-selection-warning" role="status">
          Select at least one variable to extract a dataset. You can request a
          revision with feedback or cancel this review.
        </p>
      ) : null}

      <div className="db-rag-review-actions">
        {activeMode === "step" && conceptIndex > 0 ? (
          <button
            className="review-action-secondary"
            disabled={disabled}
            onClick={() => setConceptIndex((current) => current - 1)}
            type="button"
          >
            Previous concept
          </button>
        ) : null}
        {activeMode === "all" || isFinalConcept ? (
          <button
            className="review-action-primary"
            disabled={disabled || approvedKeys.length === 0}
            onClick={() =>
              onDecision({
                action: "approve",
                selected_column_keys: approvedKeys,
              })
            }
            type="button"
          >
            Approve plan and extract
          </button>
        ) : (
          <button
            className="review-action-primary"
            disabled={disabled}
            onClick={() =>
              setConceptIndex((current) =>
                nextConceptIndex(current, groups.length),
              )
            }
            type="button"
          >
            Approve &amp; continue
          </button>
        )}
        <button
          className="review-action-primary"
          disabled={disabled || !feedback.trim()}
          onClick={revise}
          type="button"
        >
          Request revision
        </button>
        <button
          className="review-action-secondary"
          disabled={disabled}
          onClick={() => onDecision({ action: "cancel" })}
          type="button"
        >
          Cancel review
        </button>
      </div>
    </section>
  );
}
