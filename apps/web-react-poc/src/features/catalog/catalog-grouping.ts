import type { CatalogProgram } from "./model";

export type CatalogGrouping = "direction" | "department";

export interface CatalogGroup {
  key: string;
  code: string | null;
  name: string;
  programs: CatalogProgram[];
}

const catalogCodeOrder = new Intl.Collator("ru", { numeric: true });

export function groupCatalogPrograms(
  programs: readonly CatalogProgram[],
  grouping: CatalogGrouping,
): CatalogGroup[] {
  const groups = new Map<string, CatalogGroup>();
  for (const program of programs) {
    const memberships = grouping === "direction"
      ? [{
        key: program.direction_key || "unassigned",
        code: program.directionCode,
        name: program.directionName || program.directionCode || "Направление не указано",
      }]
      : program.departments.map(({ externalKey, code, name }) => ({ key: externalKey, code, name }));

    if (memberships.length === 0) {
      memberships.push({ key: "unassigned", code: null, name: "Кафедра не указана или не подтверждена" });
    }
    for (const membership of memberships) {
      const group = groups.get(membership.key);
      if (group) group.programs.push(program);
      else groups.set(membership.key, { ...membership, programs: [program] });
    }
  }

  return [...groups.values()].sort((left, right) => (
    Number(!left.code) - Number(!right.code)
    || catalogCodeOrder.compare(left.code ?? "", right.code ?? "")
    || catalogCodeOrder.compare(left.name, right.name)
  ));
}
