import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { SemanticText } from "./SemanticText";

describe("SemanticText", () => {
  it("keeps the exact text while mapping known roles to presentation classes", () => {
    const spans = [
      { role: "malware", text: "Malware" },
      { role: "tool", text: " Tool" },
      { role: "product", text: " Product" },
      { role: "actor", text: " Actor" },
      { role: "campaign", text: " Campaign" },
      { role: "proper_name", text: " Proper name" },
      { role: "english_term", text: " English term" },
      { role: "technical", text: " Technical" },
      { role: "technical_literal", text: " Literal" },
      { role: "ioc", text: " IOC" },
      { role: "path", text: " Path" },
      { role: "command", text: " Command" },
      { role: "protocol_field", text: " Protocol field" },
      { role: "text", text: " Plain" },
      { role: "source", text: " Source" },
      { role: "proof", text: " Proof" },
      { role: "future_role", text: " Future" },
    ];
    const text = spans.map((span) => span.text).join("");
    const { container } = render(
      <p>
        <SemanticText text={text} spans={spans} />
      </p>,
    );

    expect(container.textContent).toBe(text);
    for (const role of [
      "malware",
      "tool",
      "product",
      "actor",
      "campaign",
      "proper-name",
      "english-term",
      "technical",
      "technical-literal",
      "ioc",
      "path",
      "command",
      "protocol-field",
    ]) {
      expect(container.querySelector(`.semantic-${role}`)).not.toBeNull();
    }
    expect(container.querySelector(".semantic-future_role")).toBeNull();
    expect(container.querySelectorAll("span")).toHaveLength(13);
  });

  it("renders plain text when spans do not reconstruct the block text", () => {
    const text = "Original text";
    const { container } = render(
      <p>
        <SemanticText
          text={text}
          spans={[{ role: "malware", text: "Changed text" }]}
        />
      </p>,
    );

    expect(container.textContent).toBe(text);
    expect(container.querySelector("span")).toBeNull();
  });
});
