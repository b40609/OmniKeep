/** 設定 › 一般 › 外部 AI（MCP）(MCP_ENABLED). */
export const MCP_ENABLED_KEY = 'MCP_ENABLED'

export const MCP_ACCESS_NOTICE =
  '打開後，連上的外部 AI 可以讀到你全部的收藏，包含要登入才看得到的頁面。'

interface McpField {
  value?: unknown
  env_available?: boolean
  env_value?: unknown
}

/**
 * True when saving these changes switches external AI (MCP) on while it is off now.
 * Turning it off never asks and takes effect immediately.
 */
export function turnsMcpOn(
  field: McpField | undefined,
  values: Record<string, unknown>,
  reset: string[],
): boolean {
  if (!field || field.value === true) return false
  if (reset.includes(MCP_ENABLED_KEY)) return field.env_available === true && field.env_value === true
  return values[MCP_ENABLED_KEY] === true
}
