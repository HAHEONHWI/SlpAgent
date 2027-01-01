import AsyncStorage from "@react-native-async-storage/async-storage";
import * as SecureStore from "expo-secure-store";

// Firebase session blobs can exceed SecureStore's ~2 KB item limit, so values are chunked.
const PREFIX = "slpai.auth.";
const CHUNK = 1800;

const idFor = (key: string) => PREFIX + key.replace(/[^A-Za-z0-9._-]/g, "_");

async function writeChunks(id: string, value: string) {
  const n = Math.max(1, Math.ceil(value.length / CHUNK));
  await SecureStore.setItemAsync(`${id}.n`, String(n));
  for (let i = 0; i < n; i++) await SecureStore.setItemAsync(`${id}.${i}`, value.slice(i * CHUNK, (i + 1) * CHUNK));
}

async function readChunks(id: string): Promise<string | null> {
  const nRaw = await SecureStore.getItemAsync(`${id}.n`);
  if (!nRaw) return null;
  const parts: string[] = [];
  for (let i = 0; i < Number(nRaw); i++) {
    const part = await SecureStore.getItemAsync(`${id}.${i}`);
    if (part == null) return null;
    parts.push(part);
  }
  return parts.join("");
}

async function clearChunks(id: string) {
  const nRaw = await SecureStore.getItemAsync(`${id}.n`);
  const n = nRaw ? Number(nRaw) : 0;
  await SecureStore.deleteItemAsync(`${id}.n`);
  for (let i = 0; i < n; i++) await SecureStore.deleteItemAsync(`${id}.${i}`);
}

/** AsyncStorage-compatible adapter that keeps the Firebase session in the platform keystore. */
export const securePersistence = {
  async getItem(key: string): Promise<string | null> {
    const id = idFor(key);
    const stored = await readChunks(id);
    if (stored != null) return stored;
    const legacy = await AsyncStorage.getItem(key);
    if (legacy != null) {
      await writeChunks(id, legacy);
      await AsyncStorage.removeItem(key);
    }
    return legacy;
  },
  async setItem(key: string, value: string): Promise<void> {
    await writeChunks(idFor(key), value);
    await AsyncStorage.removeItem(key);
  },
  async removeItem(key: string): Promise<void> {
    await clearChunks(idFor(key));
    await AsyncStorage.removeItem(key);
  },
};
