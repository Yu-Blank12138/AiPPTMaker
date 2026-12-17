import { ApiError, request } from '@/api/client'
import type { components } from '@/api/schema'
import { tokenStore } from '@/features/auth/token'

type Schemas = components['schemas']

export type UserPublic = Schemas['UserPublic']
export type TokenResponse = Schemas['TokenResponse']
/** login / register 请求体字段一致，统一用 LoginRequest */
export type Credentials = Schemas['LoginRequest']

/** 本地开发使用的模拟会话，只用于预览前端，不具备后端访问权限。 */
const LOCAL_ADMIN_SESSION: TokenResponse = {
  access_token: 'aippt-local-admin',
  token_type: 'bearer',
  user: {
    id: '00000000-0000-4000-8000-000000000001',
    email: 'admin@example.com',
    created_at: '2026-10-23T00:00:00Z',
  },
}

export function register(payload: Credentials) {
  return request<TokenResponse>('/auth/register', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

/** 开发账号优先登录本地后端；后端不可用时回退模拟会话，其他账号仍由后端校验。 */
export async function login(payload: Credentials): Promise<TokenResponse> {
  if (import.meta.env.DEV && payload.email === 'admin' && payload.password === 'admin') {
    try {
      return await request<TokenResponse>('/auth/login', {
        method: 'POST',
        body: JSON.stringify({ email: LOCAL_ADMIN_SESSION.user.email, password: payload.password }),
      })
    } catch (error) {
      // 账号或参数错误应正常显示；仅后端不可用时允许前端预览。
      if (error instanceof ApiError && error.status < 500) throw error
      return LOCAL_ADMIN_SESSION
    }
  }

  return request<TokenResponse>('/auth/login', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

/** 恢复模拟会话时尝试换取后端凭证，普通会话仍请求后端获取用户信息。 */
export async function fetchCurrentUser(): Promise<UserPublic> {
  if (import.meta.env.DEV && tokenStore.get() === LOCAL_ADMIN_SESSION.access_token) {
    const session = await login({ email: 'admin', password: 'admin' })
    tokenStore.set(session.access_token)
    return session.user
  }

  return request<UserPublic>('/auth/me')
}
