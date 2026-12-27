import { labelText, labelTitle, resolveLabel, type LabelMap } from "@/lib/strategy-labels";

/**
 * A Nautilus strategy id as the strategy's real name and version ("SOL Momentum v7", Patch D20); the id stays visible
 * on hover. An id without a known label is shown as it is.
 */
export function StrategyName({ id, labels }: { id: string | null | undefined; labels: LabelMap }) {
  if (!id) return <>—</>;
  const label = resolveLabel(id, labels);
  return (
    <span data-testid="strategy-name" data-strategy-id={id} data-labelled={label ? "yes" : "no"} title={labelTitle(id, label)}>
      {label ? labelText(label) : id}
    </span>
  );
}

/** Several ids, comma separated. */
export function StrategyNames({ ids, labels }: { ids: string[]; labels: LabelMap }) {
  if (ids.length === 0) return <>—</>;
  return (
    <>
      {ids.map((id, i) => (
        <span key={id}>
          {i > 0 && ", "}
          <StrategyName id={id} labels={labels} />
        </span>
      ))}
    </>
  );
}
