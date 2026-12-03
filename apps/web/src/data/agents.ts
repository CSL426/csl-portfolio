import type { AgentPreview } from '@/types/agent'

export const agents: AgentPreview[] = [
  {
    id: 'claude',
    name: 'Claude',
    desc: 'Anthropic Claude Haiku 5.5，回覆快，適合公開聊天。',
    status: 'live',
  },
  {
    id: 'gemini',
    name: 'Gemini',
    desc: 'Google Gemini 3.5 Flash-Lite，走免費方案，對話可能被 Google 用來改進服務。',
    status: 'live',
  },
  { id: 'echo', name: 'Echo', desc: 'Pipeline 測試，把訊息回傳給你。', status: 'live' },
]

export const defaultAgentId = 'claude'

export const quickQuestions = ['他的技術專長是什麼？', '他做過哪些專案？', 'ai-config 是什麼？', '怎麼聯絡他？']

export const chatHint = '輸入訊息開始對話，或點下面的問題。輸入框下方可以切換模型。'
