/**
 * EXEC-TOKEN-USAGE-SUM-1 — bir CLI sürecinin stream-json olaylarından token/maliyet toplamı.
 *
 * Eskiden `runClaude` her `result` olayında `lastUsage = ev.usage` diye üzerine
 * yazıyordu. Arka plan görevi bildirimiyle (`<task-notification>`) devam eden bir
 * oturum birden çok `result` yayar; böylece yalnız SON parçanın usage'ı kaydediliyor,
 * dökümle karşılaştırıldığında per-item kayıtlar %11,8 eksik kalıyordu.
 *
 * CLI sözleşmesi (2.1.296 ikilisindeki alan açıklamalarından):
 *   - `result.usage` — "MAIN AGENT LOOP ONLY … per-turn": her result yalnız kendi
 *     turunun ana döngü kullanımını taşır → TOPLANIR.
 *   - `result.total_cost_usd` ve `result.modelUsage` — süreç boyunca biriken toplam
 *     ("read the latest result rather than summing across results"; alt ajanlar dahil)
 *     → toplanmaz, SON (en büyük) değer alınır. Toplamak çift sayardı.
 *   - `result.num_turns` — turun kendi sayısı → toplanır.
 *
 * Ayrıca ana döngünün API çağrılarından bağlam boyu izlenir (alt ajan olayları —
 * `parent_tool_use_id` dolu — hariç): `ctx_first` ilk çağrının, `ctx_last` son
 * çağrının girdi bağlamı (input + cache_read + cache_creation). Aynı mesaj kimliği
 * birden çok olayla gelebilir (her içerik bloğu ayrı); kimlik başına son usage sayılır.
 */

const USAGE_FIELDS = [
  "input_tokens",
  "output_tokens",
  "cache_read_input_tokens",
  "cache_creation_input_tokens",
];

function _num(value) {
  return Number.isFinite(value) ? value : 0;
}

function _contextOf(usage) {
  return _num(usage?.input_tokens) + _num(usage?.cache_read_input_tokens) + _num(usage?.cache_creation_input_tokens);
}

export class UsageTally {
  constructor() {
    this._usage = null;          // result.usage toplamı (ana döngü)
    this._resultCount = 0;
    this._numTurns = 0;
    this._costUsd = null;        // son result'taki biriken toplam
    this._modelUsage = null;     // son result'taki biriken model dökümü
    this._callIds = [];          // ana döngü API çağrıları (sıralı, tekil)
    this._callUsage = new Map(); // mesaj kimliği → son görülen usage
  }

  /** Ana döngüden bir `assistant` olayı (alt ajan olayları yok sayılır). */
  addAssistant(ev) {
    if (!ev || ev.type !== "assistant" || ev.parent_tool_use_id) return;
    const msg = ev.message || {};
    if (!msg.usage || msg.model === "<synthetic>") return;
    const id = msg.id || `anon-${this._callIds.length}`;
    if (!this._callUsage.has(id)) this._callIds.push(id);
    this._callUsage.set(id, msg.usage);
  }

  /** Bir `result` olayı. */
  addResult(ev) {
    if (!ev || ev.type !== "result") return;
    this._resultCount += 1;
    if (ev.usage) {
      const sum = this._usage || Object.fromEntries(USAGE_FIELDS.map((k) => [k, 0]));
      for (const key of USAGE_FIELDS) sum[key] += _num(ev.usage[key]);
      this._usage = sum;
    }
    this._numTurns += _num(ev.num_turns);
    if (Number.isFinite(ev.total_cost_usd)) {
      this._costUsd = Math.max(this._costUsd ?? 0, ev.total_cost_usd);
    }
    if (ev.modelUsage && typeof ev.modelUsage === "object") this._modelUsage = ev.modelUsage;
  }

  /** Olay türüne göre yönlendirir — `runClaude` her satır için çağırır. */
  add(ev) {
    if (ev?.type === "assistant") this.addAssistant(ev);
    else if (ev?.type === "result") this.addResult(ev);
  }

  /** Toplanan `result.usage` (hiç result yoksa null — eski davranışla aynı). */
  get usage() {
    return this._usage ? { ...this._usage } : null;
  }

  /** Yanıta eklenen ölçüm alanları (hepsi isteğe bağlı okunur). */
  stats() {
    const first = this._callIds.length ? this._callUsage.get(this._callIds[0]) : null;
    const last = this._callIds.length ? this._callUsage.get(this._callIds[this._callIds.length - 1]) : null;
    return {
      cost_usd: this._costUsd,
      num_turns: this._numTurns,
      result_count: this._resultCount,
      api_calls: this._callIds.length,
      ctx_first: first ? _contextOf(first) : null,
      ctx_last: last ? _contextOf(last) : null,
      model_usage: this._modelUsage,
    };
  }
}

/**
 * Hata yanıtına eklenecek ölçüm alanları: `runClaude` reddettiği hataya o ana kadarki
 * `usage` / `usageStats`'ı iliştirir; hiç olay gelmediyse boş nesne (gövde değişmez).
 */
export function usageFieldsOf(err) {
  if (!err || (!err.usage && !err.usageStats)) return {};
  return { usage: err.usage ?? null, usage_stats: err.usageStats ?? null };
}
