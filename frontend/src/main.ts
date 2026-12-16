import { createApp } from 'vue'
import { createPinia } from 'pinia'
import 'element-plus-secondary/theme-chalk/dark/css-vars.css'
import './style.less'
import App from './App.vue'
import router from './router'
import { i18n } from './i18n'
import VueDOMPurifyHTML from 'vue-dompurify-html'
import { applyInitialTheme } from '@/utils/theme'
import { useUserStore } from '@/stores/user'
import { loginProblem, prepareWorkbench, takeWorkbenchRedirect, workbenchLaunch } from '@/workbench/login'

// import 'element-plus/dist/index.css'
applyInitialTheme()

const app = createApp(App)
const pinia = createPinia()

app.use(pinia)
app.use(i18n)
app.use(VueDOMPurifyHTML)

async function mount() {
  if (workbenchLaunch) {
    if (!(await prepareWorkbench(useUserStore()))) return
    const target = takeWorkbenchRedirect()
    await router.replace(loginProblem.value ? '/login?view=account' : target)
  }
  app.use(router)
  app.mount('#app')
}
void mount()
