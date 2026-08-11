import { useEffect, useState } from "react";

/** 延迟一段时间才把最新值"发布"出去——下单面板的强平价/保证金预估
 * (Task 25a)每次打字都调一次预览接口会把后端打成筛子,这里把请求节流到
 * 用户停止输入之后再发。
 */
export function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);

  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);

  return debounced;
}
