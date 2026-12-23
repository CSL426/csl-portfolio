import { ref, toValue, type MaybeRefOrGetter } from 'vue'

export interface ChatMessage {
  role: 'user' | 'agent'
  text: string
  agent?: string
}

interface ChatResponse {
  agent: string
  text: string
  extra: Record<string, unknown>
}

// `agent` is read on every send, so a picker bound to it switches models mid-chat.
export function useChat(agent?: MaybeRefOrGetter<string | undefined>) {
  const messages = ref<ChatMessage[]>([])
  const pending = ref(false)
  const error = ref<string | null>(null)
  // Bumped by clear(), so a reply to a conversation the visitor already cleared
  // is dropped instead of reappearing in the empty chat.
  let generation = 0
  let inFlight: AbortController | null = null

  async function send(message: string): Promise<void> {
    const trimmed = message.trim()
    if (!trimmed) return
    const turn = generation
    const controller = new AbortController()
    inFlight = controller
    messages.value = [...messages.value, { role: 'user', text: trimmed }]
    pending.value = true
    error.value = null
    try {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ message: trimmed, agent: toValue(agent) }),
        signal: controller.signal,
      })
      if (res.status === 429) {
        throw new Error('訊息太頻繁，請稍後再試。')
      }
      if (!res.ok) {
        const body = await res.text()
        throw new Error(`API ${res.status}: ${body}`)
      }
      const data = (await res.json()) as ChatResponse
      if (turn !== generation) return
      messages.value = [...messages.value, { role: 'agent', text: data.text, agent: data.agent }]
    } catch (e) {
      if (turn !== generation) return
      error.value = e instanceof Error ? e.message : 'unknown error'
    } finally {
      if (turn === generation) pending.value = false
      if (inFlight === controller) inFlight = null
    }
  }

  // The conversation lives on the server, so clearing only the list would let
  // the next reply keep using context the visitor can no longer see.
  async function clear(): Promise<void> {
    generation += 1
    inFlight?.abort()
    inFlight = null
    messages.value = []
    pending.value = false
    error.value = null
    try {
      const res = await fetch('/api/chat/session', { method: 'DELETE' })
      if (!res.ok) throw new Error(`API ${res.status}`)
    } catch {
      error.value = '無法清除伺服器上的對話，請稍後再試。'
    }
  }

  return { messages, pending, error, send, clear }
}
