import { useState } from 'react';
import { Link2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { FORM } from '@/design-system';
import type { ProjectMapPreview, ProjectMatchType, ProjectSummary } from '@/utils/api/types';

type Props = {
  isOpen: boolean;
  models: string[];
  projects: ProjectSummary[];
  preview: ProjectMapPreview | null;
  isPreviewing?: boolean;
  isSubmitting?: boolean;
  onClose: () => void;
  onInvalidatePreview: () => void;
  onPreview: (projectKey: string, reassignConflicts: boolean, values: string[], matchType: ProjectMatchType) => void;
  onApply: (projectKey: string, reassignConflicts: boolean, values: string[], matchType: ProjectMatchType) => void;
};

function parseProductList(raw: string): string[] {
  return raw
    .split(/[\s,;、，；]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export default function MapModelsDialog({
  isOpen,
  models,
  projects,
  preview,
  isPreviewing = false,
  isSubmitting = false,
  onClose,
  onInvalidatePreview,
  onPreview,
  onApply,
}: Props) {
  const [projectKey, setProjectKey] = useState('');
  const [reassignConflicts, setReassignConflicts] = useState(false);
  const [matchType, setMatchType] = useState<ProjectMatchType>('MODEL');
  const [productText, setProductText] = useState('');
  const [error, setError] = useState('');

  const [prevOpen, setPrevOpen] = useState(isOpen);
  if (prevOpen !== isOpen) {
    setPrevOpen(isOpen);
    if (isOpen) {
      setProjectKey(projects[0]?.project_key ?? '');
      setReassignConflicts(false);
      setMatchType('MODEL');
      setProductText('');
      setError('');
    }
  }

  const busy = isPreviewing || isSubmitting;
  const values = matchType === 'PRODUCT' ? parseProductList(productText) : models;
  const typeLabel = matchType === 'PRODUCT' ? '产品' : '型号';

  return (
    <Dialog open={isOpen} onOpenChange={(open) => !open && !busy && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Link2 className="h-5 w-5 text-primary" />
            映射所选{typeLabel}
          </DialogTitle>
          <DialogDescription>
            将 {values.join('、') || `所选${typeLabel}`} 精确映射到人工项目。
            PRODUCT 规则优先于型号规则（同机型按 adb product 拆分运营商变体）。SEED / LEGACY / 空归属不算冲突。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3 py-1">
          <div className="flex items-center gap-2 text-sm" data-testid="map-match-type">
            <span className="text-muted-foreground">规则类型</span>
            {(['MODEL', 'PRODUCT'] as const).map((option) => (
              <label key={option} className="flex items-center gap-1">
                <input
                  type="radio"
                  name="map-match-type"
                  className="accent-primary"
                  data-testid={`map-match-type-${option.toLowerCase()}`}
                  checked={matchType === option}
                  onChange={() => {
                    setMatchType(option);
                    setError('');
                    onInvalidatePreview();
                  }}
                />
                {option === 'MODEL' ? '型号（model）' : '产品（product）'}
              </label>
            ))}
          </div>
          {matchType === 'PRODUCT' ? (
            <input
              type="text"
              value={productText}
              onChange={(event) => {
                setProductText(event.target.value);
                setError('');
                onInvalidatePreview();
              }}
              placeholder="adb product 串，逗号分隔，如 MLD-LX3-Movi, MLD-LX3-Entel"
              data-testid="map-product-input"
              className={FORM.input}
            />
          ) : null}
          {projects.length === 0 ? (
            <p className={FORM.error}>请先新建一个项目，再映射{typeLabel}。</p>
          ) : (
            <select
              value={projectKey}
              onChange={(e) => {
                setProjectKey(e.target.value);
                setError('');
                onInvalidatePreview();
              }}
              data-testid="map-project-select"
              className={FORM.select}
            >
              <option value="" disabled>选择目标项目</option>
              {projects.map((project) => (
                <option key={project.project_key} value={project.project_key}>
                  {project.display_name}（{project.project_key}）
                </option>
              ))}
            </select>
          )}
          <label className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              className="accent-primary"
              data-testid="map-reassign-conflicts"
              checked={reassignConflicts}
              onChange={(event) => {
                setReassignConflicts(event.target.checked);
                onInvalidatePreview();
              }}
            />
            覆盖已属于其他人工项目的设备
          </label>
          {preview ? (
            <div className="rounded-md border px-3 py-2 text-sm" data-testid="map-preview">
              <p>将归入 {preview.will_assign} 台 · 已在目标项目 {preview.already_in_target} 台</p>
              {preview.will_assign > 0 && (
                <p className="mt-1 text-warning">
                  将改归属 {preview.will_assign} 台设备；当前属 SEED / LEGACY 项目的设备不视为冲突，会直接迁入且不出现在冲突列表。
                </p>
              )}
              {preview.conflicts.length > 0 ? (
                <p className="mt-1 text-warning">
                  冲突 {preview.conflicts.length} 台
                  （{preview.conflicts.map((item) => item.serial).slice(0, 5).join('、')}
                  {preview.conflicts.length > 5 ? '…' : ''}）
                </p>
              ) : null}
              {preview.unknown_models.length > 0 ? (
                <p className="mt-1 text-warning" data-testid="map-unknown-models">
                  应用会把 {preview.unknown_models.length} 个当前 fleet 未见过的{typeLabel}写入该项目的 match_{matchType === 'PRODUCT' ? 'products' : 'models'}（不会被阻断）：{preview.unknown_models.join('、')}
                </p>
              ) : null}
            </div>
          ) : null}
          {error ? <p className={FORM.error}>{error}</p> : null}
        </div>
        <DialogFooter>
          <Button type="button" variant="ghost" onClick={onClose} disabled={busy}>
            取消
          </Button>
          <Button
            type="button"
            variant="outline"
            data-testid="map-preview-btn"
            disabled={busy || !projectKey || values.length === 0}
            onClick={() => {
              if (!projectKey) {
                setError('请选择目标项目');
                return;
              }
              onPreview(projectKey, reassignConflicts, values, matchType);
            }}
          >
            {isPreviewing ? '预览中…' : '预览'}
          </Button>
          <Button
            type="button"
            data-testid="map-apply-btn"
            disabled={
              busy
              || !projectKey
              || values.length === 0
              || !preview
              || (preview.conflicts.length > 0 && !reassignConflicts)
            }
            onClick={() => {
              if (!projectKey) {
                setError('请选择目标项目');
                return;
              }
              onApply(projectKey, reassignConflicts, values, matchType);
            }}
          >
            {isSubmitting ? '应用中…' : '应用'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
