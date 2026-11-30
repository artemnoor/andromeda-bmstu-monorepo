import assert from "node:assert/strict";

// Read-only internal consistency check. This does not independently validate
// PDF contents or the semantic quality of the assigned subject categories.
const origin = (process.argv[2] ?? "https://andromedabmstu.ru").replace(/\/$/, "");
async function read(path) {
  const response = await fetch(`${origin}${path}`, { signal: AbortSignal.timeout(30000), cache: "no-store" });
  assert(response.ok, `${path}: HTTP ${response.status}`);
  return response.json();
}
const release = (await read("/api/v1/release")).release_key;
const snapshot = await read("/data/prof-test-profile-snapshot.json");
assert.equal(snapshot.release.release_key, release, "Profile snapshot belongs to another release");

async function pages(path) {
  const items = [];
  const cursors = new Set();
  let cursor;
  do {
    const query = new URLSearchParams({ limit: "100", ...(cursor ? { cursor } : {}) });
    const page = await read(`${path}?${query}`);
    assert.equal(page.page.release_key, release, `Release changed while reading ${path}`);
    items.push(...page.items);
    cursor = page.page.next_cursor;
    assert(!cursor || !cursors.has(cursor), `Repeated cursor for ${path}`);
    if (cursor) cursors.add(cursor);
  } while (cursor);
  return items;
}

const plans = new Map((await pages("/api/v1/study-plans")).map((plan) => [plan.external_key, plan]));
const failures = [];
let rowsChecked = 0;
let semestersChecked = 0;
let nextProfile = 0;
async function worker() {
  while (nextProfile < snapshot.profiles.length) {
    const profile = snapshot.profiles[nextProfile++];
    const plan = plans.get(profile.plan_key);
    assert(plan, `Missing plan ${profile.plan_key}`);
    const items = await pages(`/api/v1/study-plans/${encodeURIComponent(profile.plan_key)}/items`);
    const groups = new Map();
    const categories = new Map();
    const keys = new Set();
    let mainHours = 0;
    let assignedHours = 0;
    for (const item of items) {
      rowsChecked++;
      if (keys.has(item.external_key)) failures.push({ plan: profile.plan_key, problem: "duplicate item key", item: item.external_key });
      keys.add(item.external_key);
      const hours = item.hours == null ? null : Number(item.hours);
      const credits = item.credits == null || item.credits === "" ? null : Number(item.credits);
      if (hours !== null && credits !== null && credits > 0 && Math.abs(hours - credits * 36) > 0.01) {
        failures.push({ plan: profile.plan_key, problem: "hours/credits", item: item.external_key, hours, credits });
      }
      const title = (item.discipline_name ?? "").toLocaleLowerCase("ru");
      const physical = item.general_education_category === "physical_education" || (title.includes("физическ") && title.includes("культур"));
      const additional = ["optional", "non_credit"].includes(item.workload_scope) || (physical && (credits ?? 0) === 0);
      if (additional) continue;
      mainHours += hours ?? 0;
      if (item.semester != null) groups.set(item.semester, (groups.get(item.semester) ?? 0) + (hours ?? 0));
      const general = physical || item.general_education_category === "choice_unresolved";
      if (general) continue;
      const category = item.subject_classification;
      if (!category || category.taxonomy_key !== snapshot.taxonomy.taxonomy_key || category.taxonomy_version !== snapshot.taxonomy.taxonomy_version) {
        failures.push({ plan: profile.plan_key, problem: "missing professional category", item: item.external_key });
        continue;
      }
      if ((hours ?? 0) > 0) {
        categories.set(category.category_code, (categories.get(category.category_code) ?? 0) + hours);
        assignedHours += hours;
      }
    }
    if (mainHours !== plan.total_academic_hours) failures.push({ plan: profile.plan_key, problem: "main total", expected: plan.total_academic_hours, actual: mainHours });
    for (const semester of plan.semester_totals ?? []) {
      semestersChecked++;
      if (semester.hours != null && (groups.get(semester.semester) ?? 0) !== semester.hours) {
        failures.push({ plan: profile.plan_key, problem: "semester total", semester: semester.semester, expected: semester.hours, actual: groups.get(semester.semester) ?? 0 });
      }
    }
    const keysToCheck = new Set([...categories.keys(), ...Object.keys(profile.category_hours)]);
    if (assignedHours !== profile.assigned_hours || [...keysToCheck].some((key) => (categories.get(key) ?? 0) !== (profile.category_hours[key] ?? 0))) {
      failures.push({ plan: profile.plan_key, problem: "profile category totals" });
    }
  }
}
await Promise.all([worker(), worker()]);
assert.equal((await read("/api/v1/release")).release_key, release, "Release changed during audit");
console.log(JSON.stringify({ release, plansChecked: snapshot.profiles.length, rowsChecked, semestersChecked, failureCount: failures.length, failures }, null, 2));
if (failures.length) process.exitCode = 1;
