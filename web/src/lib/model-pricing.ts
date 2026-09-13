interface TokenPrice {
  readonly inputUsdPerToken: string;
  readonly outputUsdPerToken: string;
}

const PER_MILLION_FORMAT = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 6,
});

function perMillionTokens(value: string): string {
  return PER_MILLION_FORMAT.format(Number(value) * 1_000_000);
}

export function modelTokenPriceLabel(price: TokenPrice): string {
  return `$${perMillionTokens(price.inputUsdPerToken)} input · $${perMillionTokens(price.outputUsdPerToken)} output / 1M tokens`;
}
