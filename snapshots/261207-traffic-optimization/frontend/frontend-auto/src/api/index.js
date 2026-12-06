import axios from 'axios'
const api = axios.create({ baseURL: '', timeout: 30000 })
let mutationEpoch = 0
export const getMutationEpoch = () => mutationEpoch
api.interceptors.request.use((cfg) => {
  const token = localStorage.getItem('access_token')
  if (token) cfg.headers.Authorization = 'Bearer ' + token
  return cfg
})
api.interceptors.response.use((r) => {
  if (r.config.method !== 'get' && r.config.method !== 'head') mutationEpoch++
  return r
}, (err) => {
  if (err.response?.status === 401) {
    localStorage.removeItem('access_token')
    location.href = '/login'
  }
  return Promise.reject(err)
})
export default api
