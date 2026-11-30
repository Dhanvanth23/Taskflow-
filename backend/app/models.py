"""Pydantic request and response models for TaskFlow API."""

from typing import List, Literal, Optional
from pydantic import BaseModel, Field


class DeviceRegisterRequest(BaseModel):
    token: str = Field(..., min_length=10, max_length=4096)
    platform: str = Field(default="web", max_length=64)
    browser: str = Field(default="unknown", max_length=128)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class DeviceUnregisterRequest(BaseModel):
    token: Optional[str] = Field(default=None, max_length=4096)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class TestNotificationRequest(BaseModel):
    token: Optional[str] = Field(default=None, max_length=4096)


class TaskCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    priority: Literal["low", "medium", "high"] = "medium"
    dueDate: Optional[str] = None
    dueTime: Optional[str] = None
    reminderAt: Optional[str] = None
    reminderEnabled: bool = True
    recurrenceType: Literal["none", "daily", "weekly"] = "daily"
    recurrenceTime: Optional[str] = None
    recurrenceDays: List[int] = Field(default_factory=list)
    maxReminders: int = Field(default=5, ge=1, le=20)
    followUpInterval: Optional[int] = Field(default=15, ge=1, le=1440)
    estimatedDurationMinutes: int = Field(default=30, ge=5, le=480)
    deadlineAt: Optional[str] = None
    aiSchedule: bool = False


class TaskUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)
    status: Optional[Literal["pending", "completed"]] = None
    priority: Optional[Literal["low", "medium", "high"]] = None
    dueDate: Optional[str] = None
    dueTime: Optional[str] = None
    reminderAt: Optional[str] = None
    reminderEnabled: Optional[bool] = None
    recurrenceType: Optional[Literal["none", "daily", "weekly"]] = None
    recurrenceTime: Optional[str] = None
    recurrenceDays: Optional[List[int]] = None
    maxReminders: Optional[int] = Field(default=None, ge=1, le=20)
    followUpInterval: Optional[int] = Field(default=None, ge=1, le=1440)
    estimatedDurationMinutes: Optional[int] = Field(default=None, ge=5, le=480)
    deadlineAt: Optional[str] = None
    aiSchedule: Optional[bool] = None


class TaskReminderUpdateRequest(BaseModel):
    reminderEnabled: bool
    reminderAt: Optional[str] = None
    recurrenceType: Optional[Literal["none", "daily", "weekly"]] = None
    recurrenceTime: Optional[str] = None
    recurrenceDays: Optional[List[int]] = None
    maxReminders: Optional[int] = Field(default=None, ge=1, le=20)
    followUpInterval: Optional[int] = Field(default=None, ge=1, le=1440)


class RescheduleRequest(BaseModel):
    option: Literal["auto", "15m", "30m", "1h", "tonight", "tomorrow", "custom"] = "auto"
    customReminderAt: Optional[str] = None
    reason: Optional[str] = Field(default=None, max_length=500)
    deviceId: Optional[str] = Field(default=None, max_length=128)


class SnoozeRequest(BaseModel):
    option: Literal["5m", "15m", "30m", "1h"]
    deviceId: Optional[str] = Field(default=None, max_length=128)


class CompleteReminderRequest(BaseModel):
    deviceId: Optional[str] = Field(default=None, max_length=128)


class AgentSettingsUpdateRequest(BaseModel):
    aiSchedulingEnabled: Optional[bool] = None
    aiReschedulingEnabled: Optional[bool] = None
    workStartHour: Optional[int] = Field(default=None, ge=0, le=23)
    workEndHour: Optional[int] = Field(default=None, ge=1, le=23)
    quietStartHour: Optional[int] = Field(default=None, ge=0, le=23)
    quietEndHour: Optional[int] = Field(default=None, ge=0, le=23)
    maxPostponements: Optional[int] = Field(default=None, ge=1, le=20)
    reminderFrequencyMinutes: Optional[int] = Field(default=None, ge=5, le=1440)
    maxRemindersPerTask: Optional[int] = Field(default=None, ge=1, le=20)
    preferredSnoozeMinutes: Optional[List[int]] = None
    timezone: Optional[str] = Field(default=None, max_length=64)
