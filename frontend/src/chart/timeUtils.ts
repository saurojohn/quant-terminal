/** ISO 时间字符串 → lightweight-charts 要的 UTC 秒数时间戳。
 * 库要求 UTCTimestamp 是**秒**,`Date.getTime()` 给的是毫秒——差一个 1000
 * 倍数会让整条时间轴错位到几万年后,这个换算集中在一处,不在各调用点各自写一遍。 */
export function toChartTime(iso: string): number {
  return Math.floor(new Date(iso).getTime() / 1000);
}
