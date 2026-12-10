"""generative_agents.model.llm_model"""

import time
import re
import logging
import requests
from .text_normalize import normalize_llm_output

timing_logger = logging.getLogger("llm_timing")


class LLMModel:
    def __init__(self, config):
        self._api_key = config["api_key"]
        self._base_url = config["base_url"]
        self._model = config["model"]
        self._summary = {"total": [0, 0, 0]}
        self._token_summary: dict[str, list[int]] = {}  # caller → [prompt, completion, total]
        self._last_usage: dict[str, int] | None = None
        self._cumulative_tokens = {"prompt": 0, "completion": 0, "total": 0}

        self._handle = self.setup(config)
        self._enabled = True

    def setup(self, config):
        raise NotImplementedError(
            "setup is not support for " + str(self.__class__)
        )

    def completion(
        self,
        prompt,
        retry=10,
        callback=None,
        failsafe=None,
        return_type=None,
        caller="llm_normal",
        **kwargs
    ):
        response = None
        self._last_usage = None  # reset，避免 stale data
        self._summary.setdefault(caller, [0, 0, 0])
        call_start = time.perf_counter()
        attempts = 0
        for _ in range(retry):
            attempts += 1
            try:
                output = self._completion(prompt, return_type, **kwargs)
                output = normalize_llm_output(output, return_type)
                self._summary["total"][0] += 1
                self._summary[caller][0] += 1
                if callback:
                    response = callback(output)
                else:
                    response = output
            except Exception as e:
                print(f"LLMModel.completion() caused an error: {e}")
                time.sleep(5)
                response = None
                continue
            if response is not None:
                break
        pos = 2 if response is None else 1
        self._summary["total"][pos] += 1
        self._summary[caller][pos] += 1

        # ── token tracking ──
        usage = self._last_usage
        prompt_tok = usage.get("prompt", 0) if usage else 0
        completion_tok = usage.get("completion", 0) if usage else 0
        total_tok = prompt_tok + completion_tok
        if usage:
            self._token_summary.setdefault(caller, [0, 0, 0])
            self._token_summary[caller][0] += prompt_tok
            self._token_summary[caller][1] += completion_tok
            self._token_summary[caller][2] += total_tok
            self._token_summary.setdefault("total", [0, 0, 0])
            self._token_summary["total"][0] += prompt_tok
            self._token_summary["total"][1] += completion_tok
            self._token_summary["total"][2] += total_tok
            self._cumulative_tokens["prompt"] += prompt_tok
            self._cumulative_tokens["completion"] += completion_tok
            self._cumulative_tokens["total"] += total_tok
        self._last_usage = None

        timing_logger.info(
            "llm_call caller=%s model=%s attempts=%d ok=%s duration=%.2fs "
            "prompt_tok=%d completion_tok=%d total_tok=%d cumul_tok=%d",
            caller, self._model, attempts, response is not None,
            time.perf_counter() - call_start,
            prompt_tok, completion_tok, total_tok,
            self._cumulative_tokens["total"],
        )
        return response or failsafe

    def _completion(self, prompt, return_type, **kwargs):
        raise NotImplementedError(
            "_completion is not support for " + str(self.__class__)
        )

    def is_available(self):
        return self._enabled  # and self._summary["total"][2] <= 10

    def get_summary(self):
        des = {}
        for k, v in self._summary.items():
            tok = self._token_summary.get(k, [0, 0, 0])
            des[k] = "S:{},F:{}/R:{} tok(p:{:,},c:{:,},t:{:,})".format(
                v[1], v[2], v[0], tok[0], tok[1], tok[2])
        return {
            "model": self._model,
            "summary": des,
            "cumulative_tokens": dict(self._cumulative_tokens),
        }

    def disable(self):
        self._enabled = False


class OpenAILLMModel(LLMModel):
    def setup(self, config):
        from openai import OpenAI

        client = OpenAI(api_key=self._api_key, base_url=self._base_url)
        timeout = config.get("timeout", 120)
        client = client.with_options(timeout=timeout, max_retries=0)
        return client

    @staticmethod
    def _validate_structured(parsed, return_type):
        """Validate structured output with tolerance for extra/missing `res` wrappers.

        Some OpenAI-compatible models (e.g. DeepSeek V4 Flash) occasionally
        double-wrap tool arguments as `{"res": {"res": {...}}}` or omit the
        outer `{"res": ...}` wrapper altogether.
        """
        try:
            return return_type.model_validate(parsed)
        except Exception as first_err:
            if not (isinstance(parsed, dict) and "res" in getattr(return_type, "model_fields", {})):
                raise
            # 1) Unwrap redundant outer `{"res": {"res": ...}}` layers
            candidate = parsed
            for _ in range(3):
                if (
                    isinstance(candidate, dict)
                    and set(candidate.keys()) == {"res"}
                    and isinstance(candidate["res"], dict)
                ):
                    candidate = candidate["res"]
                    try:
                        return return_type.model_validate(candidate)
                    except Exception:
                        continue
                break
            # 2) Wrap flat payload `{"summary": ...}` -> `{"res": {...}}`
            if "res" not in parsed:
                try:
                    return return_type.model_validate({"res": parsed})
                except Exception:
                    pass
            raise first_err

    def _completion(self, _prompt, return_type, temperature=0.5):
        import json

        messages = [{"role": "user", "content": _prompt}]
        kwargs = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
        }

        # [story-weaver:native-fc] 用 OpenAI native function calling 取代 magentic，
        # 解決 DeepSeek return malformed JSON（Python tuple）令 magentic parse 失敗嘅問題
        if return_type is not None:
            try:
                schema = return_type.model_json_schema()
                kwargs["tools"] = [{
                    "type": "function",
                    "function": {
                        "name": return_type.__name__,
                        "description": f"Return structured output as {return_type.__name__}",
                        "parameters": schema,
                    }
                }]
                kwargs["tool_choice"] = {
                    "type": "function",
                    "function": {"name": return_type.__name__}
                }
            except Exception:
                pass

        # DeepSeek V4 thinking mode rejects tool_choice. Structured calls need
        # the function response, so explicitly select the non-thinking mode.
        if self._model.startswith("deepseek-v4-") and return_type is not None:
            kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

        response = self._handle.chat.completions.create(**kwargs)
        # ── token tracking ──
        try:
            self._last_usage = {
                "prompt": response.usage.prompt_tokens,
                "completion": response.usage.completion_tokens,
            }
        except Exception:
            self._last_usage = None
        choice = response.choices[0]
        message = choice.message

        # 優先拎 function call 嘅 structured output
        if message.tool_calls and len(message.tool_calls) > 0:
            raw_args = message.tool_calls[0].function.arguments
            try:
                parsed = json.loads(raw_args)
                validated = self._validate_structured(parsed, return_type)
                return validated.res
            except (json.JSONDecodeError, Exception):
                # JSON parse 失敗 → 試 regex extract
                json_match = re.search(r'\{.*\}', raw_args, re.DOTALL)
                if json_match:
                    try:
                        parsed = json.loads(json_match.group())
                        validated = self._validate_structured(parsed, return_type)
                        return validated.res
                    except Exception:
                        pass
                raise

        # Fallback: 冇 tool call → 試 text content
        ret = message.content or ""
        ret = re.sub(r"<think>.*</think>", "", ret, flags=re.DOTALL)
        if return_type is not None and ret:
            try:
                parsed = json.loads(ret)
                validated = self._validate_structured(parsed, return_type)
                return validated.res
            except json.JSONDecodeError:
                json_match = re.search(r'\{.*\}', ret, re.DOTALL)
                if json_match:
                    try:
                        parsed = json.loads(json_match.group())
                        validated = self._validate_structured(parsed, return_type)
                        return validated.res
                    except Exception:
                        pass
        return ret or ""


class OllamaLLMModel(LLMModel):
    def setup(self, config):
        return None

    def ollama_chat(self, messages, temperature, response_format=None):
        headers = {
            "Content-Type": "application/json"
        }
        params = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        if response_format:
            params["response_format"] = response_format

        response = requests.post(
            url=f"{self._base_url}/chat/completions",
            headers=headers,
            json=params,
            stream=False,
            timeout=300
        )
        return response.json()

    def _completion(self, prompt, return_type, temperature=0.5):
        import json
        
        # Generate JSON schema from the Pydantic model for structured output
        response_format = None
        if return_type is not None:
            try:
                schema = return_type.model_json_schema()
                response_format = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": return_type.__name__,
                        "strict": True,
                        "schema": schema
                    }
                }
            except Exception:
                pass
        
        messages = [{"role": "user", "content": prompt}]
        response = self.ollama_chat(messages=messages, temperature=temperature, response_format=response_format)

        # ── token tracking ──
        try:
            usage = response.get("usage", {})
            self._last_usage = {
                "prompt": usage.get("prompt_tokens", 0),
                "completion": usage.get("completion_tokens", 0),
            }
        except Exception:
            self._last_usage = None

        if response and len(response.get("choices", [])) > 0:
            ret = response["choices"][0]["message"]["content"]
            # 从输出结果中过滤掉<think>标签内的文字，以免影响后续逻辑
            ret = re.sub(r"<think>.*</think>", "", ret, flags=re.DOTALL)
            
            # Parse and validate the response using the Pydantic model
            if return_type is not None:
                try:
                    # Try to parse as JSON and validate with Pydantic
                    parsed = json.loads(ret)
                    validated = return_type.model_validate(parsed)
                    return validated.res
                except json.JSONDecodeError:
                    # If JSON parsing fails, try to extract JSON from the text
                    json_match = re.search(r'\{.*\}', ret, re.DOTALL)
                    if json_match:
                        try:
                            parsed = json.loads(json_match.group())
                            validated = return_type.model_validate(parsed)
                            return validated.res
                        except (json.JSONDecodeError, Exception):
                            pass
                    # If all parsing fails, return the raw text
                    return ret
                except Exception as e:
                    print(f"OllamaLLMModel: Failed to validate response: {e}")
                    return ret
            return ret
        return ""


def create_llm_model(llm_config):
    """Create llm model。api_key 空咗會自動讀環境變數（Render 部署安全）。"""
    import os as _os

    config = dict(llm_config)
    # [story-weaver:deploy] api_key 同 base_url 如果 config 入面係空，就讀 env var
    if not config.get("api_key", "").strip():
        config["api_key"] = _os.environ.get("DEEPSEEK_API_KEY", "")
    if not config.get("base_url", "").strip():
        config["base_url"] = _os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

    if config["provider"] == "ollama":
        return OllamaLLMModel(config)

    elif config["provider"] == "openai":
        return OpenAILLMModel(config)
    else:
        raise NotImplementedError(
            "llm provider {} is not supported".format(llm_config["provider"])
        )
