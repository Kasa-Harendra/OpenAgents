import { create } from 'zustand';
import toast from '../utils/toast';
import { conversationApi } from '../lib/api';

export interface Message {
  id: string;
  role: 'user' | 'assistant';
  content: any; // Can be string or JSON object for tool outputs
  timestamp: number;
  type?: 'prompt' | 'tool_output' | 'agent_response' | 'error' | 'complete' | 'status' | 'tasks_decomposed' | 'agent_start' | 'content_chunk';
  agentName?: string;
}

export interface PendingApproval {
  approval_id: string;
  session_id: string;
  agent_name?: string;
  tool_name: string;
  tool_input: string;
  risk_level: 'low' | 'medium' | 'high';
  reason: string;
  preset: string;
  step?: number;
}

export interface QuestionOption {
  id: string;
  label: string;
  description?: string | null;
}

export interface PendingQuestion {
  question_id: string;
  session_id: string;
  agent_name?: string;
  question: string;
  options: QuestionOption[];
  multi_select: boolean;
  allow_custom: boolean;
  step?: number;
}

export interface Chat {
  id: string;
  title: string;
  messages: Message[];
  createdAt: number;
  updatedAt: number;
  isTyping?: boolean;
  baseDirectory: string | null;
}

interface ChatState {
  chats: Chat[];
  activeChatId: string | null;
  socket: WebSocket | null;
  isConnected: boolean;
  pendingApprovals: Record<string, PendingApproval[]>;
  pendingQuestions: Record<string, PendingQuestion[]>;
  loadConversations: () => Promise<void>;
  loadConversationDetails: (id: string) => Promise<void>;
  addChat: (title?: string) => Promise<string>;
  removeChat: (id: string) => Promise<void>;
  setActiveChat: (id: string | null) => void;
  addMessage: (chatId: string, role: 'user' | 'assistant', content: any, type?: Message['type'], agentName?: string) => void;
  updateLastMessage: (chatId: string, content: any, type?: Message['type'], isAppend?: boolean) => void;
  updateChatTitle: (id: string, title: string) => Promise<void>;
  connect: () => void;
  disconnect: () => void;
  sendMessage: (content: string) => void;
  respondToApproval: (
    sessionId: string,
    approvalId: string,
    approved: boolean,
    rememberForSession?: boolean,
    reason?: string
  ) => void;
  answerQuestion: (
    sessionId: string,
    questionId: string,
    answers: string[],
    customText?: string
  ) => void;
  cancelExecution: () => void;
  setBaseDirectory: (path: string | null) => void;
  setIsTyping: (chatId: string, isTyping: boolean) => void;
  chatMode: 'multiagent' | 'chat';
  setChatMode: (mode: 'multiagent' | 'chat') => void;
}

export const useChatStore = create<ChatState>((set, get) => ({
  chats: [],
  activeChatId: null,
  socket: null,
  isConnected: false,
  pendingApprovals: {},
  pendingQuestions: {},
  chatMode: 'multiagent',
  
  loadConversations: async () => {
    try {
      const convos = await conversationApi.listConversations();
      const currentChats = get().chats;
      const mergedChats: Chat[] = convos.map((c) => {
        const existing = currentChats.find((x) => x.id === c.convo_id);
        return {
          id: c.convo_id,
          title: c.title,
          messages: existing?.messages || [],
          createdAt: new Date(c.created_at).getTime(),
          updatedAt: new Date(c.updated_at).getTime(),
          baseDirectory: existing?.baseDirectory || null,
          isTyping: existing?.isTyping || false,
        };
      });

      set({ chats: mergedChats });

      const currentActiveId = get().activeChatId;
      if (!currentActiveId && mergedChats.length > 0) {
        get().setActiveChat(mergedChats[0].id);
      } else if (currentActiveId) {
        get().loadConversationDetails(currentActiveId);
      }
    } catch (err) {
      console.error('Failed to load conversations from backend:', err);
    }
  },

  loadConversationDetails: async (id: string) => {
    try {
      const details = await conversationApi.getConversation(id);
      set((state) => ({
        chats: state.chats.map((c) =>
          c.id === id
            ? {
                ...c,
                title: details.title || c.title,
                messages: details.messages || [],
                baseDirectory: details.base_directory ?? c.baseDirectory,
              }
            : c
        ),
      }));
    } catch (err) {
      console.error(`Failed to load details for conversation ${id}:`, err);
    }
  },

  setBaseDirectory: (path) => set((state) => ({
    chats: state.chats.map((chat) =>
      chat.id === state.activeChatId ? { ...chat, baseDirectory: path } : chat
    ),
  })),

  setIsTyping: (chatId, isTyping) => set((state) => ({
    chats: state.chats.map((chat) =>
      chat.id === chatId ? { ...chat, isTyping } : chat
    ),
  })),

  setChatMode: (mode) => set({ chatMode: mode }),
  
  addChat: async (title?: string) => {
    try {
      const created = await conversationApi.createConversation({
        title: title || 'New Chat',
      });
      const newChat: Chat = {
        id: created.convo_id,
        title: created.title,
        messages: [],
        createdAt: new Date(created.created_at).getTime(),
        updatedAt: new Date(created.updated_at).getTime(),
        baseDirectory: null,
        isTyping: false,
      };
      set((state) => ({
        chats: [newChat, ...state.chats.filter((c) => c.id !== newChat.id)],
        activeChatId: newChat.id,
      }));
      return newChat.id;
    } catch (err) {
      console.error('Failed to create conversation on backend, creating locally:', err);
      const fallbackChat: Chat = {
        id: crypto.randomUUID(),
        title: title || 'New Chat',
        messages: [],
        createdAt: Date.now(),
        updatedAt: Date.now(),
        baseDirectory: null,
        isTyping: false,
      };
      set((state) => ({
        chats: [fallbackChat, ...state.chats],
        activeChatId: fallbackChat.id,
      }));
      return fallbackChat.id;
    }
  },
  
  removeChat: async (id: string) => {
    try {
      await conversationApi.deleteConversation(id);
    } catch (err) {
      console.error(`Failed to delete conversation ${id} from server:`, err);
    }
    set((state) => {
      const remainingChats = state.chats.filter((c) => c.id !== id);
      const newActiveId = state.activeChatId === id
        ? (remainingChats.length > 0 ? remainingChats[0].id : null)
        : state.activeChatId;
      return {
        chats: remainingChats,
        activeChatId: newActiveId,
      };
    });
    toast.success('Conversation deleted');
  },
  
  setActiveChat: (id) => {
    set({ activeChatId: id });
    if (id) {
      const chat = get().chats.find((c) => c.id === id);
      if (chat && chat.messages.length === 0) {
        get().loadConversationDetails(id);
      }
    }
  },
  
  addMessage: (chatId, role, content, type, agentName) => {
    const newMessage: Message = {
      id: Math.random().toString(36).substring(7),
      role,
      content,
      timestamp: Date.now(),
      type,
      agentName
    };
    set((state) => ({
      chats: state.chats.map((chat) =>
        chat.id === chatId
          ? { ...chat, messages: [...chat.messages, newMessage] }
          : chat
      ),
    }));
  },

  updateLastMessage: (chatId, content, type, isAppend) => {
    set((state) => ({
      chats: state.chats.map((chat) => {
        if (chat.id === chatId && chat.messages.length > 0) {
          const updatedMessages = [...chat.messages];
          const lastIndex = updatedMessages.length - 1;
          const lastMessage = updatedMessages[lastIndex];
          
          const newContent = isAppend ? (lastMessage.content || '') + content : content;
          
          updatedMessages[lastIndex] = {
            ...lastMessage,
            content: newContent,
            type: type || lastMessage.type
          };
          
          return { ...chat, messages: updatedMessages };
        }
        return chat;
      }),
    }));
  },
  
  updateChatTitle: async (id, title) => {
    set((state) => ({
      chats: state.chats.map((chat) =>
        chat.id === id ? { ...chat, title } : chat
      ),
    }));
    try {
      await conversationApi.updateConversation(id, { title });
    } catch (err) {
      console.error(`Failed to sync updated title for ${id}:`, err);
    }
  },

  connect: () => {
    const { socket: existingSocket } = get();
    if (existingSocket && (existingSocket.readyState === WebSocket.OPEN || existingSocket.readyState === WebSocket.CONNECTING)) return;

    const newSocket = new WebSocket('ws://localhost:8000/ws');

    newSocket.onopen = () => {
      console.log('WebSocket Connected');
      set({ isConnected: true });
    };

    newSocket.onclose = () => {
      console.log('WebSocket Disconnected');
      set({ isConnected: false, socket: null });
      
      // Attempt to reconnect after 3 seconds
      setTimeout(() => {
        const { isConnected } = get();
        if (!isConnected) {
            console.log('Attempting to reconnect...');
            get().connect();
        }
      }, 3000);
    };

    newSocket.onmessage = (event) => {
      const { activeChatId, addMessage, updateLastMessage } = get();
      if (!activeChatId) return;

      try {
        const data = JSON.parse(event.data);
        const { type, agent_name, content, chunk, session_id } = data;
        
        const targetChatId = session_id || activeChatId;
        
        const currentChat = get().chats.find(c => c.id === targetChatId);
        if (!currentChat) return;
        
        const lastMsg = currentChat.messages[currentChat.messages.length - 1];

        if (type === 'approval_required' && content && typeof content === 'object') {
          const approval: PendingApproval = {
            approval_id: content.approval_id,
            session_id: targetChatId,
            agent_name: agent_name || undefined,
            tool_name: content.tool_name || 'unknown_tool',
            tool_input: typeof content.tool_input === 'string' ? content.tool_input : JSON.stringify(content.tool_input ?? ''),
            risk_level: content.risk_level || 'high',
            reason: content.reason || 'Tool requires user approval before execution.',
            preset: content.preset || 'workspace-write',
            step: data.step,
          };
          set((state) => ({
            pendingApprovals: {
              ...state.pendingApprovals,
              [targetChatId]: [
                ...(state.pendingApprovals[targetChatId] || []).filter(
                  (a) => a.approval_id !== approval.approval_id
                ),
                approval,
              ],
            },
          }));
          return;
        }

        if (type === 'user_question' && content && typeof content === 'object') {
          const rawOptions = Array.isArray(content.options) ? content.options : [];
          const normalizedOptions: QuestionOption[] = rawOptions
            .map((opt: any, idx: number) => {
              if (typeof opt === 'string') {
                return { id: opt, label: opt, description: null };
              }
              if (opt && typeof opt === 'object') {
                const label = String(opt.label ?? opt.name ?? opt.value ?? opt.id ?? `Option ${idx + 1}`);
                return {
                  id: String(opt.id ?? opt.value ?? label),
                  label,
                  description: opt.description ? String(opt.description) : null,
                };
              }
              return null;
            })
            .filter((o: QuestionOption | null): o is QuestionOption => Boolean(o && o.label));

          const question: PendingQuestion = {
            question_id: content.question_id,
            session_id: targetChatId,
            agent_name: agent_name || undefined,
            question: String(content.question || 'Please clarify:'),
            options: normalizedOptions,
            multi_select: Boolean(content.multi_select),
            allow_custom: content.allow_custom !== undefined ? Boolean(content.allow_custom) : true,
            step: data.step,
          };

          set((state) => ({
            pendingQuestions: {
              ...state.pendingQuestions,
              [targetChatId]: [
                ...(state.pendingQuestions[targetChatId] || []).filter(
                  (q) => q.question_id !== question.question_id
                ),
                question,
              ],
            },
          }));
          return;
        }

        if (type === 'agent_error') {
          // Show agent errors as toasts and don't add to chat to avoid clutter
          toast.error(`${agent_name ? agent_name + ': ' : ''}${content}`, {
            duration: 5000,
            position: 'top-center',
          });
          get().setIsTyping(targetChatId, false);
          return;
        }

        if (type === 'tool_error') {
          // Suppress tool errors from UI as per user request
          console.error(`Tool error in ${agent_name}:`, content);
          return;
        }
        
        if (type === 'error' || type === 'complete') {
            get().setIsTyping(targetChatId, false);
            set((state) => ({
              pendingApprovals: {
                ...state.pendingApprovals,
                [targetChatId]: [],
              },
            }));
            // Optionally, we could still add normal 'error'/complete messages if needed
            // But usually we don't display 'complete' to user unless we want a status update.
            if (type === 'error') {
                 addMessage(targetChatId, 'assistant', content, type, agent_name);
            }
            return;
        }

        if (type === 'content_chunk') {
          if (lastMsg && lastMsg.role === 'assistant' && (lastMsg.type === 'agent_response' || lastMsg.type === 'content_chunk')) {
            updateLastMessage(targetChatId, chunk, 'agent_response', true);
          } else {
            addMessage(targetChatId, 'assistant', chunk, 'agent_response', agent_name);
          }
        } else if (type === 'agent_response') {
          // If we were already streaming this response, update it with the final content instead of adding a duplicate
          if (lastMsg && lastMsg.role === 'assistant' && lastMsg.agentName === agent_name && (lastMsg.type === 'agent_response' || lastMsg.type === 'content_chunk')) {
            updateLastMessage(targetChatId, content, 'agent_response', false);
          } else {
            addMessage(targetChatId, 'assistant', content, 'agent_response', agent_name);
          }
        } else if (type === 'tool_output') {
          addMessage(targetChatId, 'assistant', content, 'tool_output', agent_name);
        } else if (type === 'status') {
          // Only update if the last message is already a status message, otherwise add a new one
          if (lastMsg && lastMsg.type === 'status') {
            updateLastMessage(targetChatId, content, 'status', false);
          } else {
            addMessage(targetChatId, 'assistant', content, 'status', agent_name);
          }
        } else {
          addMessage(targetChatId, 'assistant', content, type, agent_name);
        }
        
      } catch (error) {
        console.error('Failed to parse WebSocket message:', error);
      }
    };

    set({ socket: newSocket });
  },

  disconnect: () => {
    const { socket } = get();
    if (socket) {
        socket.onclose = null; // Prevent race condition where onclose clears new socket
        socket.onmessage = null;
        socket.onopen = null;
        socket.close();
    }
    set({ socket: null, isConnected: false });
  },

  sendMessage: (content: string) => {
    const { socket, activeChatId, addMessage, chats } = get();
    console.log('sendMessage called. Socket:', socket, 'readyState:', socket?.readyState, 'isConnected:', get().isConnected);
    
    if (!socket || socket.readyState !== WebSocket.OPEN || !activeChatId) {
       console.error("Socket not connected or no active chat. ReadyState:", socket?.readyState);
       const { addMessage } = get();
       if (activeChatId) {
            addMessage(activeChatId, 'assistant', `Error: Could not send message. Connection to backend is lost. (State: ${socket?.readyState}) Please refresh or try again.`, 'error');
       }
       return;
    }

    addMessage(activeChatId, 'user', content);
    get().setIsTyping(activeChatId, true);

    try {

    // Prepare history: last 3 prompts and ai responses (approx)
    // Filter for user/assistant roles, take last 6 messages (3 turns)
    // Truncate assistant responses to 200 chars
    const currentChat = chats.find(c => c.id === activeChatId);
    const history = currentChat?.messages
      .filter(m => m.role === 'user' || (m.role === 'assistant' && m.type === 'agent_response')) // Avoid tool outputs in history context if desired, or include them? Requirement said "no tool response"
      .slice(-6) 
      .map(m => ({
        role: m.role,
        content: m.role === 'assistant' && typeof m.content === 'string' 
          ? m.content.substring(0, 200) 
          : m.content
      })) || [];

    const payload = {
      prompt: content,
      session_id: activeChatId,
      history: history,
      base_directory: currentChat?.baseDirectory,
      chat_mode: get().chatMode
    };

      socket.send(JSON.stringify(payload));
    } catch (error) {
        console.error("Failed to send message:", error);
        addMessage(activeChatId, 'assistant', "Error: Failed to send message.", 'error');
    }
  },

  respondToApproval: (sessionId, approvalId, approved, rememberForSession = false, reason) => {
    const { socket } = get();
    set((state) => ({
      pendingApprovals: {
        ...state.pendingApprovals,
        [sessionId]: (state.pendingApprovals[sessionId] || []).filter(
          (a) => a.approval_id !== approvalId
        ),
      },
    }));
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(
        JSON.stringify({
          action: 'tool_approval',
          session_id: sessionId,
          approval_id: approvalId,
          approved,
          remember_for_session: rememberForSession,
          reason,
        })
      );
    } else {
      toast.error('Cannot send approval: socket not connected.');
    }
  },

  answerQuestion: (sessionId, questionId, answers, customText) => {
    const { socket } = get();
    set((state) => ({
      pendingQuestions: {
        ...state.pendingQuestions,
        [sessionId]: (state.pendingQuestions[sessionId] || []).filter(
          (q) => q.question_id !== questionId
        ),
      },
    }));
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(
        JSON.stringify({
          action: 'answer_question',
          session_id: sessionId,
          question_id: questionId,
          answers,
          custom_text: customText?.trim() ? customText.trim() : null,
        })
      );
    } else {
      toast.error('Cannot send answer: socket not connected.');
    }
  },

  cancelExecution: () => {
    const { socket, activeChatId, setIsTyping } = get();
    if (socket && socket.readyState === WebSocket.OPEN && activeChatId) {
      socket.send(JSON.stringify({
        action: 'cancel',
        session_id: activeChatId
      }));
      set((state) => ({
        pendingApprovals: {
          ...state.pendingApprovals,
          [activeChatId]: [],
        },
        pendingQuestions: {
          ...state.pendingQuestions,
          [activeChatId]: [],
        },
      }));
      setIsTyping(activeChatId, false);
      toast.success("Cancellation requested...");
    } else {
        toast.error("Cannot cancel: socket not connected.");
    }
  }
}));
