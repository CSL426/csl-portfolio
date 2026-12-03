export type AgentStatus = 'coming-soon' | 'live'

export interface AgentPreview {
  /** Agent name the API routes on (`/api/chat` `agent` field). */
  id: string
  name: string
  desc: string
  status: AgentStatus
}
