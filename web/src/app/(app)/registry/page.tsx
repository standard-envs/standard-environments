import { RouteStub } from "@/components/route-stub";
import { Chip } from "@/components/ui/chip";
import { listModules } from "@/modules/registry";

export default function RegistryPage() {
  const modules = listModules();

  return (
    <RouteStub
      href="/registry"
      title="Component registry"
      spec="SPEC §8.4 · §6.3"
      summary="One publishing flow for catalog apps, reward functions, custom harnesses, and UI modules. UI modules register through the same manifest shape the first-party modules use, which is what makes a third-party module marketplace a listing problem rather than an architecture problem. The UI-module section below is real: it is rendered from the live registry, and no module implementation is loaded to produce it."
    >
      <div className="mt-5">
        <div className="mb-2 flex items-center gap-2">
          <span className="section-label">UI modules</span>
          <span className="h-px flex-1 bg-border-soft" />
          <span className="font-mono text-[10.5px] text-faint">
            {modules.length} registered
          </span>
        </div>

        {modules.map((manifest) => (
          <div
            key={manifest.id}
            className="mb-[7px] rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5"
          >
            <div className="flex items-center gap-2">
              <span className="font-mono text-[12.5px] font-medium">{manifest.id}</span>
              <span className="font-mono text-[10.5px] text-faint">
                v{manifest.version}
              </span>
              <div className="flex-1" />
              <Chip tone={manifest.writes.length === 0 ? "neutral" : "accent"}>
                {manifest.writes.length === 0
                  ? "read-only"
                  : `${manifest.writes.length} writes`}
              </Chip>
            </div>
            <p className="mt-1 text-[12px] leading-relaxed text-muted">
              {manifest.description}
            </p>
            <dl className="mt-2 grid grid-cols-[76px_1fr] gap-x-3 gap-y-1 font-mono text-[11px]">
              <dt className="text-faint">requires</dt>
              <dd>{manifest.requires.join(", ") || "—"}</dd>
              <dt className="text-faint">writes</dt>
              <dd>{manifest.writes.join(", ") || "—"}</dd>
            </dl>
          </div>
        ))}
      </div>
    </RouteStub>
  );
}
