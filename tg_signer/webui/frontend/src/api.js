import axios from 'axios'
import { ElMessage } from 'element-plus'
import { ref } from 'vue'
import router from './router'

const TOKEN_KEY = 'tg_signer_auth_token'

const api = axios.create({ baseURL: '/', timeout: 90000 })

api.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response && error.response.status === 401) {
      localStorage.removeItem(TOKEN_KEY)
      if (router.currentRoute.value.path !== '/login') {
        router.push('/login')
      }
    }
    return Promise.reject(error)
  }
)

export function asArray(value) {
  return Array.isArray(value) ? value : []
}

export function asObject(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
}

export function errMsg(error) {
  return (
    (error.response && error.response.data && error.response.data.detail) ||
    error.message
  )
}

export function useList(url, errorText) {
  const list = ref([])
  const loading = ref(false)

  async function refresh() {
    loading.value = true
    try {
      const { data } = await api.get(url)
      list.value = asArray(data)
    } catch (error) {
      ElMessage.error(errorText + ': ' + errMsg(error))
    } finally {
      loading.value = false
    }
  }

  return { list, loading, refresh }
}

export async function checkAuth() {
  try {
    const { data } = await api.get('/api/auth/status')
    return data
  } catch (error) {
    return { required: false, locked_until: 0 }
  }
}

export async function login(code) {
  const { data } = await api.post('/api/auth/login', { code })
  if (data.ok) {
    localStorage.setItem(TOKEN_KEY, code)
  }
  return data
}

export function logout() {
  localStorage.removeItem(TOKEN_KEY)
}

export function hasToken() {
  return Boolean(localStorage.getItem(TOKEN_KEY))
}

export async function copyText(text) {
  const value = String(text)
  if (window.isSecureContext && navigator.clipboard) {
    await navigator.clipboard.writeText(value)
    return
  }
  const area = document.createElement('textarea')
  area.value = value
  area.setAttribute('readonly', '')
  area.style.position = 'fixed'
  area.style.top = '-9999px'
  document.body.appendChild(area)
  area.select()
  const copied = document.execCommand('copy')
  document.body.removeChild(area)
  if (!copied) throw new Error('复制失败')
}

export default api
