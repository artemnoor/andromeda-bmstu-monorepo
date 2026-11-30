import { readFile } from "node:fs/promises";
import path from "node:path";
import type { Page } from "@playwright/test";
import { programPath } from "../../src/features/catalog/program-path";
import { clearPocStorage, expect, expectHealthyBrowser, test } from "./fixtures";

const API_ORIGIN = "https://andromedabmstu.ru";
const PROGRAM_CODE = "01.03.04-03";
const SUBJECT_NAME = "Инженерная и компьютерная графика";
const STALE_CATEGORY_NAME = "Дизайн и визуальные дисциплины";
const TAXONOMY_KEY = "bmstu-subject-domain-16";

interface LiveProgram {
  readonly external_key: string;
  readonly code: string;
  readonly name: string;
}

interface LivePage<T> {
  readonly items: readonly T[];
  readonly page: { readonly next_cursor: string | null };
}

interface LiveStudyPlan {
  readonly external_key: string;
  readonly status: string;
  readonly profile_link_status: string;
  readonly item_count: number;
}

interface LiveSubjectRow {
  readonly external_key: string;
  readonly discipline_name: string;
  readonly semester: number | null;
  readonly subject_classification: {
    readonly category_code: string;
    readonly category_name: string;
  } | null;
}

interface LiveSubjectClassification {
  readonly code: string;
  readonly name: string;
  readonly staleExternalKey: string;
  readonly staleSemester: number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

async function liveJson<T>(pathname: string): Promise<T> {
  const response = await fetch(`${API_ORIGIN}${pathname}`);
  if (!response.ok) throw new Error(`Live API returned HTTP ${response.status} for ${pathname}`);
  return await response.json() as T;
}

async function livePages<T>(pathname: string): Promise<readonly T[]> {
  const items: T[] = [];
  let cursor: string | null = null;
  do {
    const url = new URL(pathname, API_ORIGIN);
    url.searchParams.set("limit", "100");
    if (cursor) url.searchParams.set("cursor", cursor);
    const page = await liveJson<LivePage<T>>(`${url.pathname}${url.search}`);
    items.push(...page.items);
    cursor = page.page.next_cursor;
  } while (cursor);
  return items;
}

async function discoverProgram(): Promise<LiveProgram> {
  const programs = await livePages<LiveProgram>("/api/v1/programs");
  const program = programs.find((item) => item.code === PROGRAM_CODE);
  if (!program) throw new Error(`The active release has no program ${PROGRAM_CODE}.`);
  return program;
}

async function liveSubjectClassification(programKey: string): Promise<LiveSubjectClassification> {
  const plans = await livePages<LiveStudyPlan>(`/api/v1/study-plans?program_key=${encodeURIComponent(programKey)}`);
  const plan = plans.find((item) => item.profile_link_status === "verified" && item.status === "parsed" && item.item_count > 0);
  if (!plan) throw new Error("The active release has no verified study plan for the program.");
  const rows = (await livePages<LiveSubjectRow>(`/api/v1/study-plans/${encodeURIComponent(plan.external_key)}/items`))
    .filter((item) => item.discipline_name === SUBJECT_NAME);
  expect(rows, "both semesters must be present in the active API").toHaveLength(2);
  const classifications = rows.map((row) => row.subject_classification);
  expect(classifications.every((classification) => classification !== null)).toBe(true);
  const codes = new Set(classifications.map((classification) => classification?.category_code));
  const names = new Set(classifications.map((classification) => classification?.category_name));
  expect(codes).toEqual(new Set(["08"]));
  expect(names.size).toBe(1);
  const name = [...names][0];
  if (typeof name !== "string") throw new Error("The active API classification has no category name.");
  const staleRow = rows.find((row) => row.semester === 2);
  if (!staleRow) throw new Error("The active API has no second-semester subject row.");
  return { code: "08", name, staleExternalKey: staleRow.external_key, staleSemester: 2 };
}

/**
 * Rewrite only the two subject rows in the built document to the previous
 * category. Both the streamed loader data and the server-rendered text are
 * changed together so the document remains a valid hydration source.
 */
function makeClassificationStale(
  html: string,
  externalKey: string,
  semester: number,
): string {
  const script = html.match(/streamController\.enqueue\(("(?:\\.|[^"\\])*")\)/);
  if (!script?.[0] || !script[1]) throw new Error("The built program document has no React Router data stream.");
  const parsed: unknown = JSON.parse(JSON.parse(script[1]) as string);
  if (!Array.isArray(parsed)) throw new Error("The program data stream is not a flattened array.");
  const stream: unknown[] = parsed;
  const subjectNameIndexes = stream.flatMap((value, index) => value === SUBJECT_NAME ? [index] : []);
  if (!subjectNameIndexes.length) throw new Error(`The built document does not contain ${SUBJECT_NAME}.`);
  const externalKeyIndex = stream.indexOf(externalKey);
  if (externalKeyIndex < 0) throw new Error(`The built document does not contain ${externalKey}.`);

  const item = stream.find((value) => {
    if (!isRecord(value)) return false;
    const references = Object.values(value);
    return references.some((reference) => reference === externalKeyIndex)
      && references.some((reference) => typeof reference === "number" && subjectNameIndexes.includes(reference));
  });
  if (!isRecord(item)) throw new Error("The built document has no data object for the second-semester subject.");
  const classificationEntry = Object.entries(item).find(([, reference]) => {
    const target = typeof reference === "number" ? stream[reference] : reference;
    return isRecord(target) && Object.values(target).some((entry) => (
      typeof entry === "number" ? stream[entry] : entry
    ) === TAXONOMY_KEY);
  });
  const classification = classificationEntry && (typeof classificationEntry[1] === "number"
    ? stream[classificationEntry[1]]
    : classificationEntry[1]);
  if (!isRecord(classification)) throw new Error("The second-semester subject has no classification object.");

  for (const value of [STALE_CATEGORY_NAME, "12", "needs_review"]) {
    if (!stream.includes(value)) stream.push(value);
  }
  const staleName = stream.indexOf(STALE_CATEGORY_NAME);
  const staleCode = stream.indexOf("12");
  const staleReview = stream.indexOf("needs_review");
  for (const [key, reference] of Object.entries(classification)) {
    const value = typeof reference === "number" ? stream[reference] : reference;
    if (typeof value !== "string" || value === TAXONOMY_KEY || value === "v1") continue;
    if (value === "classified" || value === "needs_review") classification[key] = staleReview;
    else if (/^\d{2}$/.test(value)) classification[key] = staleCode;
    else classification[key] = staleName;
  }

  let staleHtml = html.replace(
    script[0],
    `streamController.enqueue(${JSON.stringify(JSON.stringify(stream))})`,
  );
  const visiblePattern = new RegExp(
    `(<h3>${escapeRegExp(SUBJECT_NAME)}</h3><p>${semester} семестр<!-- --> · )[^<]*(</p>)`,
    "g",
  );
  const visibleRows = staleHtml.match(visiblePattern) ?? [];
  if (visibleRows.length !== 1) {
    throw new Error(`Expected one server-rendered row for semester ${semester}, found ${visibleRows.length}.`);
  }
  staleHtml = staleHtml.replace(visiblePattern, `$1${STALE_CATEGORY_NAME} · требуется проверка$2`);
  return staleHtml;
}

async function staleProgramHtml(
  slug: string,
  externalKey: string,
  semester: number,
): Promise<string> {
  const filename = path.resolve("build", "client", "programs", slug, "index.html");
  let html: string;
  try {
    html = await readFile(filename, "utf8");
  } catch {
    throw new Error(`Run the production build first: ${filename} is missing.`);
  }
  return makeClassificationStale(html, externalKey, semester);
}

/** Answer the browser's API calls from the public read-only API, not the preview proxy. */
async function proxyActiveApi(page: Page): Promise<void> {
  await page.route("**/api/v1/**", async (route) => {
    if (route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    const url = new URL(route.request().url());
    const response = await fetch(`${API_ORIGIN}${url.pathname}${url.search}`);
    await route.fulfill({
      status: response.status,
      headers: { "content-type": response.headers.get("content-type") ?? "application/json" },
      body: Buffer.from(await response.arrayBuffer()),
    });
  });
}

test.beforeEach(async ({ page }) => clearPocStorage(page));

test("a direct program open replaces a stale second-semester classification with the active API", async ({ page, diagnostics }) => {
  test.setTimeout(120_000);
  const program = await discoverProgram();
  const pathname = programPath(program);
  const slug = pathname.slice("/programs/".length);
  const active = await liveSubjectClassification(program.external_key);
  const staleHtml = await staleProgramHtml(slug, active.staleExternalKey, active.staleSemester);

  // The document is a real prerender: SEO content is present before hydration,
  // the first semester already has the active category, and the second semester
  // still describes the previous classification.
  expect(staleHtml).toContain(`<h1>${program.name}</h1>`);
  expect(staleHtml).toContain(`1 семестр<!-- --> · ${active.name}`);
  expect(staleHtml).toContain(`${active.staleSemester} семестр<!-- --> · ${STALE_CATEGORY_NAME}`);

  await proxyActiveApi(page);
  await page.route(`**${pathname}`, async (route) => {
    if (route.request().resourceType() !== "document") {
      await route.continue();
      return;
    }
    await route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body: staleHtml });
  });

  await page.goto(`${pathname}#subjects`);
  const rows = page.locator("li").filter({
    has: page.getByRole("heading", { level: 3, name: SUBJECT_NAME, exact: true }),
  });
  await expect(rows).toHaveCount(2);
  for (let index = 0; index < 2; index += 1) {
    await expect(rows.nth(index)).toContainText(active.name);
    await expect(rows.nth(index)).not.toContainText(STALE_CATEGORY_NAME);
  }
  await expect(page.getByRole("heading", { level: 1, name: program.name })).toBeVisible();
  expectHealthyBrowser(diagnostics);
});
