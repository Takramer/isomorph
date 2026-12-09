// URL slug generator -- a faithful JS port of ref.py.

const MAX_TITLE = 20;

export function slugify(title, maxLen) {
  if ([...title].length > MAX_TITLE) throw new RangeError("title too long");
  if (maxLen < 1) throw new RangeError("max_len must be >= 1");
  let text = title.normalize("NFKD").replace(/\p{M}/gu, "");
  text = text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  if (text.length > maxLen) text = text.slice(0, maxLen).replace(/-+$/, "");
  return text;
}
