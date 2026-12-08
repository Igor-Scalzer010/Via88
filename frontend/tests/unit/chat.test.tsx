import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { MessageText } from "@/components/ai-elements/chat";

test("mensagens mantêm parágrafos, quebras simples, negrito e HTML escapado", () => {
  const { container } = render(
    <MessageText
      content={"**Feridos graves**\r\nPrimeiro detalhe.\r\n \r\n<img src=x>\nSegundo detalhe."}
    />,
  );
  const paragraphs = container.querySelectorAll("p");
  expect(paragraphs).toHaveLength(2);
  expect(paragraphs[0].textContent).toBe("Feridos graves\nPrimeiro detalhe.");
  expect(paragraphs[1].textContent).toBe("<img src=x>\nSegundo detalhe.");
  expect(screen.getByText("Feridos graves").tagName).toBe("STRONG");
  expect(container.querySelector("img")).toBeNull();
});
