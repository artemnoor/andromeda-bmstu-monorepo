import assert from "node:assert/strict";

const origin = (process.argv[2] ?? "http://127.0.0.1:4181").replace(/\/$/, "");
async function read(path) {
  const response = await fetch(`${origin}${path}`, { signal: AbortSignal.timeout(20000), cache: "no-store" });
  assert(response.ok, `${path}: HTTP ${response.status}`);
  return response.json();
}

const release = await read("/api/v1/release");
const snapshot = await read("/data/prof-test-profile-snapshot.json");
assert.equal(snapshot.release.release_key, release.release_key, "Profile snapshot belongs to another release");
assert(snapshot.total_curriculum_rows > 0, "Profile snapshot contains no curriculum rows");
assert.equal(snapshot.profiles.length, snapshot.selected_plan_count, "Profile coverage is incomplete");
// Optional, non-credit and general education rows are intentionally excluded
// from professional-interest profiles; they must not be mistaken for missing
// classifications. Require complete coverage of the eligible rows instead.
const sum = (field) => snapshot.profiles.reduce((total, profile) => total + profile[field], 0);
assert.equal(sum("plan_item_count"), snapshot.total_curriculum_rows, "Snapshot row totals disagree");
assert.equal(sum("assigned_rows"), snapshot.assigned_rows, "Snapshot assignment totals disagree");
assert.equal(sum("classified_rows"), snapshot.classified_rows, "Snapshot classified totals disagree");
assert.equal(sum("review_rows"), snapshot.review_rows, "Snapshot review totals disagree");
assert.equal(snapshot.classified_rows + snapshot.review_rows, snapshot.assigned_rows, "Unsupported classification statuses");
assert.equal(snapshot.total_curriculum_rows - sum("excluded_rows"), snapshot.assigned_rows, "An eligible row has no category");
const plans = await read("/api/v1/study-plans?limit=100");
assert.equal(plans.page.release_key, release.release_key, "Plans came from another release");
const plan = plans.items.find((entry) => entry.status === "parsed" && entry.profile_link_status === "verified" && entry.item_count > 0);
assert(plan, "No verified nonempty study plan is available for the live category check");
const items = await read(`/api/v1/study-plans/${encodeURIComponent(plan.external_key)}/items?limit=100`);
assert.equal(items.page.release_key, release.release_key, "Curriculum came from another release");
assert(items.items.length > 0, "The live curriculum sample is empty");
const eligibleItems = items.items.filter((entry) => {
  const title = (entry.discipline_name ?? "").toLocaleLowerCase("ru");
  return !["optional", "non_credit"].includes(entry.workload_scope)
    && !entry.general_education_category
    && !(title.includes("физическ") && title.includes("культур"));
});
assert(eligibleItems.length > 0, "Live sample has no eligible curriculum rows");
assert(eligibleItems.every((entry) => entry.subject_classification?.taxonomy_key === snapshot.taxonomy.taxonomy_key
  && entry.subject_classification?.taxonomy_version === snapshot.taxonomy.taxonomy_version
  && ["classified", "needs_review"].includes(entry.subject_classification?.review_status)), "Live API lost eligible release-scoped subject categories");
const after = await read("/api/v1/release");
assert.equal(after.release_key, release.release_key, "Active release changed during verification");
console.log(JSON.stringify({
  releaseKey: release.release_key,
  snapshotAssignedRows: snapshot.assigned_rows,
  snapshotPlans: snapshot.selected_plan_count,
  sampledLiveRows: items.items.length,
  sampledEligibleRows: eligibleItems.length,
  sampledClassifiedRows: eligibleItems.filter((entry) => entry.subject_classification).length,
}, null, 2));
