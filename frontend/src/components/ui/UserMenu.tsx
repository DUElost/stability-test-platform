import React from 'react';
import { Link } from 'react-router-dom';
import { User } from 'lucide-react';
import { cn } from '@/lib/utils';
import { TEXT, INTERACTIVE, ELEVATION } from '@/design-system/tokens';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Button } from '@/components/ui/button';

interface UserMenuItem {
  label: string;
  href?: string;
  /** href 为站点外/后端页面（如 Swagger /docs）时用 <a>，绕开前端路由 404 */
  external?: boolean;
  onClick?: () => void;
  icon?: React.ReactNode;
  destructive?: boolean;
}

interface UserMenuProps {
  username?: string;
  role?: string;
  items: UserMenuItem[];
}

const ROLE_LABELS: Record<string, string> = {
  admin: '管理员',
  user: '成员',
};

function formatRoleLabel(role: string): string {
  return ROLE_LABELS[role.toLowerCase()] ?? role;
}

export const UserMenu: React.FC<UserMenuProps> = ({ username, role, items }) => {
  const initial = username?.trim().charAt(0).toUpperCase();

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          className={cn('flex items-center gap-2 px-1.5 py-1 h-8 rounded-lg', INTERACTIVE.hover)}
          aria-label="用户菜单"
        >
          <div className="w-6 h-6 rounded-full border border-primary/25 bg-primary/10 text-primary flex items-center justify-center text-[11px] font-semibold">
            {initial ? initial : <User className="w-3.5 h-3.5" />}
          </div>
          <div className="hidden sm:flex flex-col items-start leading-none gap-0.5">
            <span className={cn('text-xs font-medium', TEXT.heading)}>{username ?? '...'}</span>
            {role && (
              <span className={cn('text-[10px]', TEXT.caption)}>{formatRoleLabel(role)}</span>
            )}
          </div>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className={cn('w-48 bg-popover text-popover-foreground', ELEVATION.dropdown)}
      >
        {items.map((item, idx) => {
          const className = item.destructive
            ? 'text-destructive-text focus:text-destructive-text focus:bg-destructive/10 hover:bg-destructive/10'
            : INTERACTIVE.menuItem;

          return (
            <React.Fragment key={idx}>
              {item.label === '__SEPARATOR__' ? (
                <DropdownMenuSeparator />
              ) : item.href ? (
                <DropdownMenuItem asChild>
                  {item.external ? (
                    <a href={item.href} target="_blank" rel="noreferrer" className={className}>
                      {item.icon}
                      <span className="ml-2">{item.label}</span>
                    </a>
                  ) : (
                    <Link to={item.href} className={className}>
                      {item.icon}
                      <span className="ml-2">{item.label}</span>
                    </Link>
                  )}
                </DropdownMenuItem>
              ) : (
                <DropdownMenuItem onClick={item.onClick} className={className}>
                  {item.icon}
                  <span className="ml-2">{item.label}</span>
                </DropdownMenuItem>
              )}
            </React.Fragment>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
};

export default UserMenu;
