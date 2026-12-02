// ========================================
// MICROPHONE PERMISSION WITHOUT SIDE EFFECTS
// ========================================
//
// APK #3 phone bug (camera reconnection loop): expo's Android permission
// request ALWAYS calls Activity.requestPermissions(), even when the
// permission is already granted (expo-modules-core PermissionsService
// .askForPermissions -> delegateRequestToActivity). Android briefly shows its
// permission activity, the app's activity pauses, React Native reports
// AppState "background" then "active" - and the camera lifecycle released
// and restarted the camera every time hands-free re-armed the microphone.
//
// Checking (get) never starts an activity; asking (request) happens only
// when the permission is really missing. Pure logic, tested by
// tests/streamLifecycle.harness.cjs.

export type PermissionApi = {
  get: () => Promise<{ granted: boolean }>;
  request: () => Promise<{ granted: boolean }>;
};

let granted = false;          // Android kills the app if the user revokes a permission: safe to cache

export async function ensureMicPermission(api: PermissionApi): Promise<boolean> {
  if (granted) return true;
  const current = await api.get();
  if (current.granted) {
    granted = true;
    return true;
  }
  const asked = await api.request();
  granted = asked.granted;
  return granted;
}

/** Tests only. */
export function resetMicPermissionCache(): void {
  granted = false;
}
