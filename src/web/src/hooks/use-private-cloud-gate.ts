// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useCallback, useEffect, useRef, useState } from "react"
import { classifyModelHost, describeCloudModel } from "@/lib/private-send-guard"

/** What the Private Mode notice shows while a cloud send waits. */
export interface CloudSendNotice {
  provider: string
  model: string
  /** The local model offered instead, when one is available. */
  localModel: string | null
}

export type CloudSendChoice = "local" | "cloud" | "cancel"

export interface PrivateCloudGate {
  /** Set while a cloud call waits for the user's choice. */
  notice: CloudSendNotice | null
  resolve: (choice: CloudSendChoice) => void
  /** Ask before `modelId` receives conversation text. Resolves to the model to
   *  use (`modelId`, or the local model the user picked instead), or null when
   *  the user cancelled. Resolves at once when the call needs no asking. */
  confirm: (modelId: string) => Promise<string | null>
  /** Without asking: may `modelId` be called now? False in Private Mode for a
   *  cloud model whose provider the user has not accepted. For automatic calls
   *  that have no user action to hang a notice on. */
  allows: (modelId: string) => boolean
}

/**
 * Private Mode's one acceptance rule. With the level at 1 or more, conversation
 * text must not reach a cloud model unannounced: the user chooses the local
 * model, accepts that provider for this private session, or cancels. The
 * accepted providers are cleared when Private Mode goes off, so turning it on
 * again asks again; a provider not yet accepted asks even after another was.
 * Every path that sends text to a model (chat send, regenerate, model-switch
 * summary, automatic verification) shares one instance of this.
 */
export function usePrivateCloudGate(level: number, localModel: string | null): PrivateCloudGate {
  const acceptedRef = useRef<Set<string>>(new Set())
  const pendingRef = useRef<((choice: CloudSendChoice) => void) | null>(null)
  const [notice, setNotice] = useState<CloudSendNotice | null>(null)
  // Mirrors acceptedRef so a consumer that renders on acceptance re-renders.
  const [, setAcceptedVersion] = useState(0)

  useEffect(() => {
    if (level < 1) {
      acceptedRef.current = new Set()
      // eslint-disable-next-line react-hooks/set-state-in-effect -- intentional reset when Private Mode goes off
      setAcceptedVersion((v) => v + 1)
      pendingRef.current?.("cancel")
    }
  }, [level])

  const resolve = useCallback((choice: CloudSendChoice) => {
    pendingRef.current?.(choice)
  }, [])

  const ask = useCallback((n: CloudSendNotice) => {
    return new Promise<CloudSendChoice>((res) => {
      pendingRef.current = (choice) => {
        pendingRef.current = null
        setNotice(null)
        res(choice)
      }
      setNotice(n)
    })
  }, [])

  const allows = useCallback((modelId: string) => {
    if (level < 1 || classifyModelHost(modelId) !== "cloud") return true
    return acceptedRef.current.has(describeCloudModel(modelId).provider)
  }, [level])

  const confirm = useCallback(async (modelId: string) => {
    if (level < 1 || classifyModelHost(modelId) !== "cloud") return modelId
    const cloud = describeCloudModel(modelId)
    if (!localModel && acceptedRef.current.has(cloud.provider)) return modelId
    const choice = await ask({ ...cloud, localModel })
    if (choice === "cancel") return null
    if (choice === "local" && localModel) return localModel
    acceptedRef.current.add(cloud.provider)
    setAcceptedVersion((v) => v + 1)
    return modelId
  }, [level, localModel, ask])

  return { notice, resolve, confirm, allows }
}
