import { getLang } from "./i18n";

// Demo presentation only: stable, illustrative rate. The API and forecasts
// remain in RUB, including budget input converted back before saving.
export const DEMO_RUB_PER_USD = 100;
export const currencySymbol = () => getLang() === "en" ? "$" : "₽";
export const displayAmount = (rub: number) => getLang() === "en" ? rub / DEMO_RUB_PER_USD : rub;
export function budgetToRub(input: string): string {
  if (getLang() !== "en" || !input.trim()) return input;
  const amount = Number(input);
  return Number.isFinite(amount) ? String(Math.round(amount * DEMO_RUB_PER_USD * 100) / 100) : input;
}
export function formatDemoMoney(rub: number, precision?: number): string {
  if (getLang() === "en") {
    return new Intl.NumberFormat("en-US", {
      style: "currency", currency: "USD",
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    }).format(displayAmount(rub));
  }
  return `${precision === 0 ? Math.round(rub).toLocaleString("ru-RU") : rub} ₽`;
}
export function localizeDemoMoneyText(text: string): string {
  if (getLang() !== "en") return text;
  return text.replace(/(\d[\d,.]*)\s*₽/g, (original, value) => {
    const n = Number(value.replace(/,/g, ""));
    return Number.isFinite(n) ? formatDemoMoney(n) : original;
  });
}
