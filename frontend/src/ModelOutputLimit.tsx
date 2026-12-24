import type {
  ModelOutputLimitInterrupt,
  ModelOption,
  ResumeInterruptPayload,
} from "./types";

interface Props {
  disabled: boolean;
  replacement?: Pick<ModelOption, "label" | "user_output_token_increment" | "incremental_output_cost"> | null;
  interrupt: ModelOutputLimitInterrupt;
  onResume(payload: ResumeInterruptPayload): void;
}

export default function ModelOutputLimit({
  disabled,
  replacement,
  interrupt,
  onResume,
}: Props) {
  return (
    <section
      aria-labelledby="model-output-limit-heading"
      className="model-output-limit-panel"
    >
      <h2 id="model-output-limit-heading">More output needed</h2>
      {replacement === undefined ? (
        <>
          <p>{interrupt.message}</p>
          <p className="model-output-limit-note">The model stays the same and continues this response.</p>
        </>
      ) : (
        <p className="model-output-limit-note">
          {interrupt.model_label} reached its output limit.{" "}
          {replacement
            ? `${replacement.label} can continue with another ${replacement.user_output_token_increment.toLocaleString("en-US")} tokens. ` +
              (replacement.incremental_output_cost
                ? `Estimated additional output cost up to ${replacement.incremental_output_cost}.`
                : "Additional output charges apply. Pricing is unavailable.")
            : "Choose a replacement to see its output allowance and cost."}
        </p>
      )}
      <div className="model-output-limit-actions">
        <button
          disabled={disabled}
          onClick={() => onResume({ action: "continue" })}
          type="button"
        >
          Continue
        </button>
        <button
          disabled={disabled}
          onClick={() => onResume({ action: "cancel" })}
          type="button"
        >
          Cancel
        </button>
      </div>
    </section>
  );
}
