interface TokenPrice {
  readonly inputUsdPerToken: string;
  readonly outputUsdPerToken: string;
}

const DECIMAL = /^([+-]?)(\d+)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/;
const MAX_EXPANSION_DIGITS = 64;

function perMillionTokens(value: string): string | null {
  const match = DECIMAL.exec(value.trim());
  if (!match) return null;

  const [, sign, integer, fraction = "", exponentText = "0"] = match;
  const digits = `${integer}${fraction}`;
  if (/^0+$/.test(digits)) return "0";
  const exponent = Number(exponentText);
  if (!Number.isSafeInteger(exponent)) return null;
  const decimalIndex = integer.length + exponent + 6;
  if (
    decimalIndex < -MAX_EXPANSION_DIGITS ||
    decimalIndex > digits.length + MAX_EXPANSION_DIGITS
  ) {
    return null;
  }
  const ungroupedInteger =
    decimalIndex <= 0
      ? "0"
      : decimalIndex >= digits.length
        ? `${digits}${"0".repeat(decimalIndex - digits.length)}`
        : digits.slice(0, decimalIndex);
  const fractional =
    decimalIndex <= 0
      ? `${"0".repeat(-decimalIndex)}${digits}`
      : decimalIndex < digits.length
        ? digits.slice(decimalIndex)
        : "";
  const normalizedInteger = ungroupedInteger.replace(/^0+(?=\d)/, "");
  const normalizedFraction = fractional.replace(/0+$/, "");
  const isZero = normalizedInteger === "0" && normalizedFraction === "";
  const groupedInteger = normalizedInteger.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${sign === "-" && !isZero ? "-" : ""}${groupedInteger}${normalizedFraction ? `.${normalizedFraction}` : ""}`;
}

export function modelTokenPriceLabel(price: TokenPrice): string {
  const input = perMillionTokens(price.inputUsdPerToken);
  const output = perMillionTokens(price.outputUsdPerToken);
  if (input === null || output === null) return "pricing unavailable";
  return `$${input} input · $${output} output / 1M tokens`;
}
