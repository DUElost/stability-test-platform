import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  THEME_STORAGE_KEY,
  ThemeProvider,
} from '@/contexts/ThemeContext';
import { THEME_PRESET_STORAGE_KEY } from '@/contexts/themePresets';
import { ThemeToggle } from './ThemeToggle';

describe('ThemeToggle（外观模式 + 4 套视觉主题选择器）', () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.classList.remove('dark');
    delete document.documentElement.dataset.uiTheme;
    vi.stubGlobal(
      'matchMedia',
      vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
        onchange: null,
      })),
    );
  });

  afterEach(() => {
    localStorage.clear();
    document.documentElement.classList.remove('dark');
    delete document.documentElement.dataset.uiTheme;
  });

  it('默认展示线性精密主题，展开下拉可切换外观模式与视觉主题并持久化', async () => {
    const user = userEvent.setup();
    render(
      <ThemeProvider>
        <ThemeToggle showLabel />
      </ThemeProvider>,
    );

    const trigger = screen.getByTestId('theme-toggle-trigger');
    expect(trigger).toHaveTextContent('线性精密 · 跟随系统');

    await user.click(trigger);

    // 切换明暗模式到深色
    const darkRadio = await screen.findByRole('radio', { name: '深色' });
    await user.click(darkRadio);
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe('dark');
    expect(document.documentElement.classList.contains('dark')).toBe(true);

    // 切换视觉主题到工业蓝图
    const cockpitItem = screen.getByTestId('theme-preset-cockpit');
    await user.click(cockpitItem);
    expect(localStorage.getItem(THEME_PRESET_STORAGE_KEY)).toBe('cockpit');
    expect(document.documentElement.dataset.uiTheme).toBe('cockpit');
    expect(trigger).toHaveTextContent('工业蓝图 · 深色');
  });
});
