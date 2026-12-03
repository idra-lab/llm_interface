 """Anthropic backend."""

import base64
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from anthropic import Anthropic, AnthropicFoundry

try:
    from llm_base import BaseLLM, encode_image, logger, resolve_config_value
except Exception:
    try:
        from ..llm_base import BaseLLM, encode_image, logger, resolve_config_value
    except Exception:
        import sys

        sys.path.append(os.path.dirname(os.path.dirname(__file__)))
        from llm_base import BaseLLM, encode_image, logger, resolve_config_value


class LLMAnthropic(BaseLLM):
    """Anthropic Messages API backend.

    Configuration keys::

        LLM_VERSION: Model name.
        API_KEY_NAME: Environment variable holding the API key.
        BASE_URL: Optional base URL. When set, the Foundry client is used.
        LLM_CONFIG: Request parameters, forwarded as-is. ``max_tokens`` is required by the API,
            so it is always sent.
    """

    PROVIDER = "anthropic"
    SUPPORTS_IMAGES = True

    DEFAULT_PARAMS = {"max_tokens": 4096}
    PARAM_ALIASES = {"max_completion_tokens": "max_tokens", "stop": "stop_sequences"}

    def _setup(self) -> None:
        """Read the Anthropic connection settings from the configuration."""
        self.api_key_name = (
            self.config.get("API_KEY_NAME") or self.config.get("API_KEY_ENV") or "ANTHROPIC_API_KEY"
        )
        self.api_key = self.config.get("API_KEY")
        self.base_url = resolve_config_value(self.config, "BASE_URL", None, allow_bare_env=True)

        logger.info("Model: %s", self.model)
        logger.info("Base URL: %s", self.base_url)
        logger.info("Request parameters: %s", self.request_params())

    def _create_client(self) -> Any:
        """Create the Anthropic client.

        Returns
        -------
        Any
            ``AnthropicFoundry`` when a base URL is configured, ``Anthropic`` otherwise.

        Raises
        ------
        ValueError
            If the API key is missing.
        """
        api_key = self.api_key or os.environ.get(self.api_key_name)
        if not api_key:
            raise ValueError(
                "Missing Anthropic API key. Set {} or provide API_KEY in the config.".format(
                    self.api_key_name
                )
            )

        if self.base_url:
            logger.info("Initializing Anthropic client with base URL: %s", self.base_url)
            return AnthropicFoundry(api_key=api_key, base_url=self.base_url)

        return Anthropic(api_key=api_key)

    @staticmethod
    def _split_system(messages: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Split system messages out of the message list, as the API expects them apart.

        Parameters
        ----------
        messages : List[Dict[str, Any]]
            Messages in the shared chat format.

        Returns
        -------
        Tuple[List[Dict[str, Any]], Optional[str]]
            The ``user``/``assistant`` conversation, and the joined system prompt (``None`` when
            no system message is present).
        """
        system_chunks: List[str] = []
        conversation: List[Dict[str, Any]] = []

        for message in messages:
            role = str(message.get("role", "user")).strip().lower()
            content = message.get("content", "")

            if role == "system":
                if isinstance(content, str) and content.strip():
                    system_chunks.append(content)
                continue

            conversation.append(
                {"role": role if role in ("user", "assistant") else "user", "content": content}
            )

        if not conversation:
            conversation.append({"role": "user", "content": ""})

        system_prompt = "\n\n".join(system_chunks)
        return conversation, (system_prompt or None)

    def _send(self, client: Any, messages: List[Dict[str, Any]]) -> Any:
        """Send a messages request.

        Parameters
        ----------
        client : Any
            The Anthropic client returned by :meth:`connect`.
        messages : List[Dict[str, Any]]
            Messages in the shared chat format.

        Returns
        -------
        Any
            The raw Anthropic message response.
        """
        conversation, system_prompt = self._split_system(messages)

        request_kwargs: Dict[str, Any] = {
            "model": self.model,
            "messages": conversation,
            **self.request_params(),
        }
        if system_prompt is not None:
            request_kwargs["system"] = system_prompt

        return client.messages.create(**request_kwargs)

    def _extract_text(self, response: Any) -> str:
        """Concatenate the text blocks of the response.

        Parameters
        ----------
        response : Any
            Raw Anthropic message response.

        Returns
        -------
        str
            The assistant answer, with non-text blocks dropped.
        """
        blocks = getattr(response, "content", None) or []
        chunks = [
            block.text
            for block in blocks
            if getattr(block, "type", None) == "text" and getattr(block, "text", None) is not None
        ]
        return "".join(chunks).strip()

    def _extract_usage(self, response: Any) -> Dict[str, int]:
        """Extract token usage, which Anthropic names input/output tokens.

        Parameters
        ----------
        response : Any
            Raw Anthropic message response.

        Returns
        -------
        Dict[str, int]
            Keys ``prompt_tokens`` and ``completion_tokens``; zeros when usage is not reported.
        """
        usage = getattr(response, "usage", None)
        if usage is None:
            return {"prompt_tokens": 0, "completion_tokens": 0}

        return {
            "prompt_tokens": int(getattr(usage, "input_tokens", 0) or 0),
            "completion_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        }

    def image_part(self, image: Any) -> Dict[str, Any]:
        """Encode an image as an Anthropic base64 image block.

        Parameters
        ----------
        image : Any
            A ``PIL.Image.Image``, or the path of an image file.

        Returns
        -------
        Dict[str, Any]
            An ``image`` content block carrying the base64 payload.
        """
        mime_type, encoded = encode_image(image)
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": mime_type, "data": encoded},
        }

    @staticmethod
    def document_part(pdf: Union[str, Path, bytes]) -> Dict[str, Any]:
        """Encode a PDF as an Anthropic base64 document block.

        Claude reads both the text and the visual content of every page, so scanned PDFs,
        tables and charts work too. Nothing is uploaded beforehand.

        Parameters
        ----------
        pdf : Union[str, Path, bytes]
            The path of a PDF file, or its raw bytes.

        Returns
        -------
        Dict[str, Any]
            A ``document`` content block carrying the base64 payload.

        Raises
        ------
        ValueError
            If the data is not a PDF.
        """
        data = pdf if isinstance(pdf, bytes) else Path(pdf).expanduser().read_bytes()
        if not data.startswith(b"%PDF"):
            raise ValueError("The file is not a PDF.")

        return {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": base64.standard_b64encode(data).decode("ascii"),
            },
        }

    def query_pdf(
        self, question: str, pdfs: List[Union[str, Path, bytes]]
    ) -> Tuple[bool, str]:
        """Ask a question about one or more PDFs.

        Parameters
        ----------
        question : str
            What to ask about the documents.
        pdfs : List[Union[str, Path, bytes]]
            PDF file paths or raw PDF bytes.

        Returns
        -------
        Tuple[bool, str]
            ``(True, answer)`` on success, ``(False, error message)`` on failure, like
            :meth:`query`.
        """
        try:
            content = [self.document_part(pdf) for pdf in pdfs]
            content.append({"type": "text", "text": question})
            messages = [{"role": "user", "content": content}]

            response = self._send(self.connect(), messages)
            self.last_usage = self._extract_usage(response)
            return True, self._extract_text(response)
        except Exception as exc:  # Same contract as query(): report, do not raise.
            logger.error("PDF request failed: %s", exc)
            return False, str(exc)


LLM = LLMAnthropic