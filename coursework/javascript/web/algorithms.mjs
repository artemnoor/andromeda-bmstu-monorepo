export function haveSameProgramCodes(firstCodes, secondCodes) {
  if (firstCodes.length !== secondCodes.length) return false;
  const codeCounts = new Map();
  for (const code of firstCodes) codeCounts.set(code, (codeCounts.get(code) || 0) + 1);
  for (const code of secondCodes) {
    const count = codeCounts.get(code);
    if (!count) return false;
    if (count === 1) codeCounts.delete(code);
    else codeCounts.set(code, count - 1);
  }
  return codeCounts.size === 0;
}

export function mergeProgramFields(...programSources) {
  const merged = new Map();
  const sources = programSources.values();
  let source = sources.next();
  while (!source.done) {
    for (const [field, value] of Object.entries(source.value)) {
      if (!merged.has(field)) merged.set(field, value);
    }
    source = sources.next();
  }
  return Object.fromEntries(merged);
}
