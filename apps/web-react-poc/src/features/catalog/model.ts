import type { components } from "@/shared/api/schema";

export type ProgramDto = components["schemas"]["EducationalProgramRecord"];
export type DirectionDto = components["schemas"]["DirectionRecord"];
export type DepartmentDto = components["schemas"]["DepartmentRecord"];

export interface CatalogDepartment {
  readonly externalKey: string;
  readonly code: string | null;
  readonly name: string;
}

export type CatalogProgram = ProgramDto & {
  directionCode: string | null;
  directionName: string | null;
  departmentCode: string | null;
  departmentName: string | null;
  departments: readonly CatalogDepartment[];
  departmentStatus: "verified" | "unresolved" | "not_stated";
  sourceUrl: string | null;
  descriptionNotice?: string | null;
};

// The source currently attaches descriptions of three 01.04.04 master's
// programs to this 01.03.04 profile. Preserve the API record, but do not
// present those descriptions as facts about this different program.
const DESCRIPTION_REVIEW_RULES = new Map<string, RegExp>([
  ["program:bmstu:01.03.04:ФН2:01.03.04-05:source:2-1", /магистерск|Математическое моделирование авиационных двигателей и энергетических установок/i],
  ["program:bmstu:09.03.01:ИУ5:09.03.01-02:source:1-1", /технических специалистов нижнего уровня/i],
]);

export type FilterOption = { value: string; label: string };
export type CatalogSearchIndex = ReadonlyMap<CatalogProgram, readonly string[]>;

function clean(value: string | null | undefined): string {
  return value?.trim() ?? "";
}

export function resolveStudyDuration(offerings: readonly string[], plan: string | null | undefined, direction: string | null | undefined): { value: string; note: string | null } {
  const offer = [...new Set(offerings.map(clean).filter(Boolean))].join(" / ");
  const planValue = clean(plan);
  if (offer) {
    const comparable = (value: string) => value.toLocaleLowerCase("ru").replace(/[.\s]/g, "");
    return { value: offer, note: planValue && comparable(offer) !== comparable(planValue) ? `По приёмному плану; учебный план: ${planValue}` : "По приёмному плану" };
  }
  if (planValue) return { value: planValue, note: "По учебному плану" };
  if (clean(direction)) return { value: clean(direction), note: "По направлению; срок для этой программы не подтверждён" };
  return { value: "Не указан", note: null };
}

export function safeExternalUrl(value: string | null | undefined): string | null {
  const candidate = clean(value);
  if (!candidate) return null;
  try {
    const parsed = new URL(candidate);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

export function firstSourceUrl(value: { sources?: Array<{ source_url?: string | null }> }): string | null {
  return value.sources?.map((source) => safeExternalUrl(source.source_url)).find(Boolean) ?? null;
}

export function normalizeCatalogProgram(
  program: ProgramDto,
  directions: ReadonlyMap<string, DirectionDto>,
  departments: ReadonlyMap<string, DepartmentDto>,
): CatalogProgram {
  const direction = directions.get(program.direction_key);
  const relations = program.department_relations ?? [];
  const resolvedDepartments = new Map<string, CatalogDepartment>();
  for (const relation of relations) {
    if (relation.verification_status !== "verified") continue;
    const department = departments.get(relation.department_key);
    if (!department) continue;
    resolvedDepartments.set(relation.department_key, {
      externalKey: relation.department_key,
      code: department.official_code ?? null,
      name: department.name,
    });
  }
  const linkedDepartments = [...resolvedDepartments.values()];
  const singleDepartment = linkedDepartments.length === 1 ? linkedDepartments[0] : undefined;
  const descriptionRequiresReview = DESCRIPTION_REVIEW_RULES.get(program.external_key)?.test(program.description ?? "") ?? false;

  return {
    ...program,
    ...(program.external_key === "program:bmstu:09.03.01:ИУ5:09.03.01-12:source:1-2" && program.description?.includes("Сроки обучение")
      ? { description: program.description.replace("Сроки обучение", "Сроки обучения") } : {}),
    ...(descriptionRequiresReview ? {
      description: null,
      descriptionNotice: program.external_key.includes(":ФН2:")
        ? "Описание программы уточняется: в источнике обнаружены сведения о других программах. Сверяйте информацию с университетом."
        : "Описание программы уточняется. Изучите дисциплины в учебном плане и сверьте сведения с университетом.",
    } : {}),
    directionCode: direction?.code ?? null,
    directionName: direction?.name ?? null,
    departmentCode: singleDepartment?.code ?? null,
    departmentName: singleDepartment?.name ?? null,
    departments: linkedDepartments,
    departmentStatus: linkedDepartments.length > 0
      ? "verified"
      : relations.length > 0
        ? "unresolved"
        : "not_stated",
    sourceUrl: firstSourceUrl(program),
  };
}

export function getCatalogOptions(programs: readonly CatalogProgram[]): {
  directions: FilterOption[];
  departments: FilterOption[];
} {
  const directions = new Map<string, string>();
  const departments = new Map<string, string>();
  for (const program of programs) {
    if (program.directionCode) {
      directions.set(program.directionCode, program.directionName || program.directionCode);
    }
    for (const department of program.departments) {
      if (department.code) departments.set(department.code, department.name || department.code);
    }
  }
  const toOptions = (values: Map<string, string>) => [...values]
    .sort(([left], [right]) => left.localeCompare(right, "ru"))
    .map(([value, name]) => ({ value, label: `${value} · ${name}` }));
  return { directions: toOptions(directions), departments: toOptions(departments) };
}

function programSearchFields(program: CatalogProgram): string[] {
  return [
    program.name,
    program.code,
    program.description,
    program.directionName,
    program.directionCode,
    ...program.departments.flatMap((department) => [department.name, department.code]),
  ]
    .map((value) => clean(value).toLocaleLowerCase("ru-RU"))
    .filter(Boolean);
}

/** Normalize each immutable catalog row once for repeated search/filter interactions. */
export function buildCatalogSearchIndex(programs: readonly CatalogProgram[]): CatalogSearchIndex {
  return new Map(programs.map((program) => [program, programSearchFields(program)]));
}

export function filterPrograms(
  programs: readonly CatalogProgram[],
  filters: { query?: string; directionCode?: string; departmentCode?: string },
  searchIndex?: CatalogSearchIndex,
): CatalogProgram[] {
  const query = clean(filters.query).toLocaleLowerCase("ru-RU");
  return programs.filter((program) => {
    if (filters.directionCode && program.directionCode !== filters.directionCode) return false;
    if (filters.departmentCode && !program.departments.some((department) => department.code === filters.departmentCode)) return false;
    if (!query) return true;
    return (searchIndex?.get(program) ?? programSearchFields(program)).some((value) => value.includes(query));
  });
}

export function russianPlural(count: number, forms: readonly [string, string, string]): string {
  const absolute = Math.abs(count) % 100;
  const last = absolute % 10;
  if (absolute > 10 && absolute < 20) return forms[2];
  if (last > 1 && last < 5) return forms[1];
  return last === 1 ? forms[0] : forms[2];
}

export function formatCount(value: number): string {
  return new Intl.NumberFormat("ru-RU").format(value);
}
