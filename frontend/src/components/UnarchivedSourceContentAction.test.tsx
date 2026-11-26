import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UnarchivedSourceContentAction } from "./UnarchivedSourceContentAction";

const SUBJECT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const COLLECTION_ID = "11111111-1111-4111-8111-111111111111";

afterEach(() => vi.unstubAllGlobals());

describe("UnarchivedSourceContentAction", () => {
  it("uploads the selected page to the archive endpoint for its collection", async () => {
    const user = userEvent.setup();
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        Response.json({ id: COLLECTION_ID, state: "archived" }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <UnarchivedSourceContentAction
          subjectId={SUBJECT_ID}
          collectionId={COLLECTION_ID}
        />
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole("button", { name: "Fournir le contenu" }),
    );
    const file = new File(["<html>page</html>"], "page.html", {
      type: "text/html",
    });
    await user.upload(
      screen.getByLabelText("Page enregistrée (HTML ou PDF)"),
      file,
    );
    fireEvent.submit(
      screen.getByRole("button", { name: "Envoyer" }).closest("form")!,
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [request, init] = fetchMock.mock.calls[0] as [
      RequestInfo | URL,
      RequestInit,
    ];
    expect(request).toBe(
      `/api/subjects/${SUBJECT_ID}/sources/${COLLECTION_ID}/content`,
    );
    expect(init.method).toBe("POST");
    expect(init.body).toBeInstanceOf(FormData);
    expect((init.body as FormData).get("file")).toBe(file);
    expect((init.body as FormData).get("declared_mime_type")).toBe("text/html");
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Contenu archivé",
    );
  });
});
