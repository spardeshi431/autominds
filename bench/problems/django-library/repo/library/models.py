from django.db import models


class Book(models.Model):
    title = models.CharField(max_length=200)
    author = models.CharField(max_length=200)
    isbn = models.CharField(max_length=20, unique=True)
    copies = models.PositiveIntegerField(default=1)


class Member(models.Model):
    name = models.CharField(max_length=200)
    email = models.EmailField(unique=True)
