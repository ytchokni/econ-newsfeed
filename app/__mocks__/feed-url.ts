/**
 * The address bar for feed tests, as Next.js keeps it: useSearchParams
 * re-renders on every URL change, including history.replaceState (Next 14.1+
 * syncs native history calls into the router). Used by the next/navigation
 * mocks in the NewsfeedContent tests.
 */
import { act } from "@testing-library/react";
import { useSyncExternalStore } from "react";

const URL_CHANGE = "test:urlchange";
const realReplaceState = History.prototype.replaceState;

function subscribe(onChange: () => void) {
  window.addEventListener(URL_CHANGE, onChange);
  return () => window.removeEventListener(URL_CHANGE, onChange);
}

const readSearch = () => window.location.search;

export function useSearchParams(): URLSearchParams {
  return new URLSearchParams(useSyncExternalStore(subscribe, readSearch, readSearch));
}

/** Sets the URL before rendering, without counting as a write by the feed. */
export function setUrl(url: string): void {
  realReplaceState.call(window.history, {}, "", url);
}

/** A client navigation (a <Link>, Back, Forward) while the feed is mounted. */
export function navigate(url: string): void {
  act(() => {
    window.history.pushState({}, "", url);
    window.dispatchEvent(new Event(URL_CHANGE));
  });
}

/** Records the feed's own URL writes in `record` and lets them reach the address bar. */
export function spyOnUrlWrites(record: jest.Mock): void {
  jest.spyOn(window.history, "replaceState").mockImplementation((data, unused, url) => {
    record(url);
    realReplaceState.call(window.history, data, unused, url);
    window.dispatchEvent(new Event(URL_CHANGE));
  });
}
