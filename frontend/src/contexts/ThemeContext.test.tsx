import { act, render, screen } from '@testing-library/react';
import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest';
import {
  ThemeProvider,
  useTheme,
  resolveTheme,
  applyResolvedTheme,
  THEME_STORAGE_KEY,
} from './ThemeContext';
import {
  applyThemePreset,
  DEFAULT_THEME_PRESET,
  THEME_PRESET_STORAGE_KEY,
} from './themePresets';

function Probe() {
  const { theme, resolvedTheme, cycleTheme, setTheme, themePreset, setThemePreset } = useTheme();
  return (
    <div>
      <span data-testid="theme">{theme}</span>
      <span data-testid="resolved">{resolvedTheme}</span>
      <span data-testid="preset">{themePreset}</span>
      <button type="button" onClick={cycleTheme}>
        cycle
      </button>
      <button type="button" onClick={() => setTheme('dark')}>
        set-dark
      </button>
      <button type="button" onClick={() => setTheme('light')}>
        set-light
      </button>
      <button type="button" onClick={() => setTheme('system')}>
        set-system
      </button>
      <button type="button" onClick={() => setThemePreset('cockpit')}>
        set-cockpit
      </button>
      <button type="button" onClick={() => setThemePreset('obsidian')}>
        set-obsidian
      </button>
    </div>
  );
}

describe('resolveTheme', () => {
  it('maps preference to resolved light/dark', () => {
    expect(resolveTheme('light', true)).toBe('light');
    expect(resolveTheme('dark', false)).toBe('dark');
    expect(resolveTheme('system', true)).toBe('dark');
    expect(resolveTheme('system', false)).toBe('light');
  });
});

describe('ThemeProvider', () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.classList.remove('dark');
    document.documentElement.style.colorScheme = '';
    delete document.documentElement.dataset.uiTheme;
  });

  afterEach(() => {
    localStorage.clear();
    document.documentElement.classList.remove('dark');
    delete document.documentElement.dataset.uiTheme;
  });

  it('defaults to system and applies class from matchMedia', () => {
    vi.stubGlobal(
      'matchMedia',
      vi.fn().mockImplementation((query: string) => ({
        matches: query.includes('dark'),
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
        onchange: null,
      })),
    );

    render(
      <ThemeProvider>
        <Probe />
      </ThemeProvider>,
    );

    expect(screen.getByTestId('theme')).toHaveTextContent('system');
    expect(screen.getByTestId('resolved')).toHaveTextContent('dark');
    expect(document.documentElement.classList.contains('dark')).toBe(true);
    expect(document.documentElement.style.colorScheme).toBe('dark');
  });

  it('persists preference and cycles light → dark → system', () => {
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

    render(
      <ThemeProvider>
        <Probe />
      </ThemeProvider>,
    );

    act(() => {
      screen.getByText('set-light').click();
    });
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe('light');
    expect(screen.getByTestId('resolved')).toHaveTextContent('light');
    expect(document.documentElement.classList.contains('dark')).toBe(false);

    act(() => {
      screen.getByText('cycle').click();
    });
    expect(screen.getByTestId('theme')).toHaveTextContent('dark');
    expect(document.documentElement.classList.contains('dark')).toBe(true);

    act(() => {
      screen.getByText('cycle').click();
    });
    expect(screen.getByTestId('theme')).toHaveTextContent('system');
  });

  it('applyResolvedTheme toggles html class', () => {
    applyResolvedTheme('dark');
    expect(document.documentElement.classList.contains('dark')).toBe(true);
    applyResolvedTheme('light');
    expect(document.documentElement.classList.contains('dark')).toBe(false);
  });

  it('defaults themePreset to precision, persists changes, and ignores invalid stored values', () => {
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

    localStorage.setItem(THEME_PRESET_STORAGE_KEY, 'unknown-theme');
    render(
      <ThemeProvider>
        <Probe />
      </ThemeProvider>,
    );

    expect(screen.getByTestId('preset')).toHaveTextContent(DEFAULT_THEME_PRESET);
    expect(document.documentElement.dataset.uiTheme).toBe('precision');

    act(() => {
      screen.getByText('set-cockpit').click();
    });
    expect(screen.getByTestId('preset')).toHaveTextContent('cockpit');
    expect(localStorage.getItem(THEME_PRESET_STORAGE_KEY)).toBe('cockpit');
    expect(document.documentElement.dataset.uiTheme).toBe('cockpit');

    act(() => {
      screen.getByText('set-obsidian').click();
    });
    expect(document.documentElement.dataset.uiTheme).toBe('obsidian');

    applyThemePreset('studio');
    expect(document.documentElement.dataset.uiTheme).toBe('studio');
  });
});
