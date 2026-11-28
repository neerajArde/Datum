// lib/properties.ts
// The Properties box holds a comma-separated list ("μC*, electrical conductivity").
// These helpers let a suggestion chip add or remove one name without touching what the researcher typed.

// "a, b ,, c" -> ["a", "b", "c"]
export function splitProperties(text: string): string[] {
  return text
    .split(",")
    .map((part) => part.trim())
    .filter((part) => part !== "");
}

// compare names ignoring case and spaces, so "Electrical Conductivity" matches "electrical  conductivity"
function sameName(a: string, b: string): boolean {
  const squash = (s: string) => s.toLowerCase().replace(/\s+/g, "");
  return squash(a) === squash(b);
}

export function hasProperty(text: string, name: string): boolean {
  return splitProperties(text).some((part) => sameName(part, name));
}

// on -> off, off -> on. Everything else in the box stays as typed.
export function toggleProperty(text: string, name: string): string {
  const parts = splitProperties(text);
  if (parts.some((part) => sameName(part, name))) {
    return parts.filter((part) => !sameName(part, name)).join(", ");
  }
  return [...parts, name].join(", ");
}
