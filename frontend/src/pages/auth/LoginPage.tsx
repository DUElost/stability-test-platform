import { useState } from 'react';
import { useNavigate, Link, useLocation, useSearchParams } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { AlertCircle } from 'lucide-react';
import { clearAppQueryCache } from '@/components/QueryProvider';
import { api, toApiError } from '@/utils/api';
import { readNamedValues } from '@/utils/forms';
import { resolvePostLoginTarget } from '@/utils/authRedirect';
import { ALERT_BOX, TEXT } from '@/design-system/tokens';
import { ThemeToggle } from '@/components/ui/ThemeToggle';
import { BrandLogo } from '@/components/brand/BrandLogo';

export default function LoginPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    // #2456：以**表单 DOM 值**为准——密码管理器直写 .value 时 React 收不到 change，
    // 只认 state 会把「已填好的登录表单」判成空（#2453 现场即此形态）。
    const values = readNamedValues(e.currentTarget as HTMLFormElement, { username, password });
    setError('');
    setLoading(true);

    try {
      await api.auth.login(values.username, values.password);
      clearAppQueryCache();
      const target = resolvePostLoginTarget(location.state, searchParams.get('next'));
      navigate(target, { replace: true });
    } catch (err: unknown) {
      setError(toApiError(err).message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="auth-grid-bg relative min-h-screen flex items-center justify-center p-4">
      <div className="absolute right-4 top-4">
        <ThemeToggle showLabel />
      </div>
      <Card className="w-full max-w-md surface-popover">
        <CardHeader className="space-y-3">
          <div className="flex justify-center">
            <BrandLogo size={64} decorative={false} className="rounded-2xl shadow-sm" />
          </div>
          <CardTitle className="text-2xl font-bold text-center">
            稳定性测试平台
          </CardTitle>
          <CardDescription className="text-center">
            请输入您的账号密码登录系统
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSubmit} className="space-y-4">
            {error && (
              <div
                role="alert"
                aria-live="assertive"
                className={`flex items-center gap-2 p-3 text-sm rounded-md ${ALERT_BOX.destructive}`}
              >
                <AlertCircle className="w-4 h-4" />
                {error}
              </div>
            )}

            <div className="space-y-2">
              <label htmlFor="username" className="text-sm font-medium">
                用户名
              </label>
              <Input
                id="username"
                name="username"
                type="text"
                autoComplete="username"
                placeholder="请输入用户名"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                required
              />
            </div>

            <div className="space-y-2">
              <label htmlFor="password" className="text-sm font-medium">
                密码
              </label>
              <Input
                id="password"
                name="password"
                type="password"
                autoComplete="current-password"
                placeholder="请输入密码"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
            </div>

            <Button
              type="submit"
              className="w-full"
              disabled={loading}
            >
              {loading ? '登录中...' : '登录'}
            </Button>
          </form>

          <div className="mt-4 text-center text-sm">
            <p className={TEXT.subtitle}>
              还没有账号？
              <Link to="/register" className="text-primary hover:underline ml-1">
                立即注册
              </Link>
            </p>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
