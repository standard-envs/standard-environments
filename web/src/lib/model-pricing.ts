interface TokenPrice {
  readonly inputUsdPerToken: string;
  readonly outputUsdPerToken: string;
}

const DECIMAL = /^([+-]?)(\d+)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/;

function perMillionTokens(value: string): string {
  const match = DECIMAL.exec(value.trim());
  if (!match) return value;

  const [, sign, integer, fraction = "", exponentText = "0"] = match;
  const digits = `${integer}${fraction}`;
  if (/^0+$/.test(digits)) return "0";
  const decimalIndex = integer.length + Number(exponentText) + 6;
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
  return `$${perMillionTokens(price.inputUsdPerToken)} input · $${perMillionTokens(price.outputUsdPerToken)} output / 1M tokens`;
}
