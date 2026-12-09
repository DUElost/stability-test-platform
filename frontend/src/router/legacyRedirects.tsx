import { Navigate, useLocation } from 'react-router-dom';
import {
  buildLegacyResultsTarget,
  buildLegacyTestSuitesTarget,
} from './legacyRedirectTargets';

export function LegacyResultsRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={buildLegacyResultsTarget(search, hash)} replace />;
}

export function LegacyTestSuitesRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={buildLegacyTestSuitesTarget(search, hash)} replace />;
}
