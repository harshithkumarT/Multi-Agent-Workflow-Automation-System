/** A plan as numbered steps, with the assumptions the planner made. Plain text only. */
export default function PlanList({ plan, assumptions }: { plan: string[]; assumptions: string[] }) {
  return (
    <>
      {plan.length > 0 && (
        <div>
          <h4 className="section-label">Plan</h4>
          <ol className="mt-1.5 max-w-[68ch] list-decimal space-y-1 pl-5 marker:text-muted marker:tabular-nums">
            {plan.map((step, index) => (
              <li key={index} className="pl-1 break-words">
                {step}
              </li>
            ))}
          </ol>
        </div>
      )}
      {assumptions.length > 0 && (
        <div>
          <h4 className="section-label">Assumptions</h4>
          <ul className="mt-1.5 max-w-[68ch] list-disc space-y-1 pl-5 marker:text-muted">
            {assumptions.map((assumption, index) => (
              <li key={index} className="pl-1 break-words">
                {assumption}
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}
